"""Run the frozen text-only SPL LoRA job on a CUDA host."""

import argparse
import json
import math
import re
from pathlib import Path

from ml.prompt import PROMPT_SHA256
from ml.records import InputError, read_json, read_jsonl, sha256, write_json


def load_job(directory):
    job = read_json(directory / 'job.json')
    settings = job['training']
    if (job['format'] != 'spl-qwen-lora-v1' or job['model_id'] != 'Qwen/Qwen3.5-4B'
            or not re.fullmatch(r'[0-9a-f]{40}', job['model_revision']) or job['prompt_sha256'] != PROMPT_SHA256
            or settings['precision'] != 'bf16' or settings['thinking'] is not False):
        raise InputError('Unsupported or stale Qwen training job')
    splits = {}
    for split in ('train', 'validation'):
        path = directory / f'{split}.jsonl'
        if sha256(path) != job['splits'][split]['messages_sha256']:
            raise InputError(f'Changed Qwen messages: {split}')
        messages = []
        for row in read_jsonl(path):
            turns = row['messages']
            if ([turn['role'] for turn in turns] != ['system', 'user', 'assistant']
                    or any(not isinstance(turn['content'], str) for turn in turns)):
                raise InputError('Expected a text-only system, user and assistant turn')
            messages.append(turns)
        if not messages or len(messages) != job['splits'][split]['rows']:
            raise InputError(f'Unexpected number of Qwen messages: {split}')
        splits[split] = messages
    return job, splits


def tokenize_row(tokenizer, turns, settings):
    prefix = tokenizer.apply_chat_template(turns[:-1], tokenize=True, add_generation_prompt=True,
                                           enable_thinking=False, return_dict=False)
    answer = tokenizer.encode(turns[-1]['content'], add_special_tokens=False) + [tokenizer.eos_token_id]
    if len(prefix) > settings['max_input_tokens'] or len(answer) > settings['max_output_tokens']:
        raise InputError('Qwen training example exceeds the inference token limits')
    return {'input_ids': prefix + answer, 'labels': [-100] * len(prefix) + answer}


def cuda_precision(torch, requested):
    if not torch.cuda.is_available():
        raise InputError('Qwen LoRA requires a CUDA device')
    native_bf16 = torch.cuda.is_bf16_supported(including_emulation=False)
    if requested == 'bf16' and not native_bf16:
        raise InputError('This GPU has no native BF16 support. Use --precision auto or fp16')
    if requested == 'auto':
        return 'bf16' if native_bf16 else 'fp16'
    return requested


def train(job, splits, output, requested_precision='bf16', *, demo=False):
    import peft
    import torch
    import transformers
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForImageTextToText, AutoTokenizer, Trainer, TrainingArguments, set_seed

    precision = cuda_precision(torch, requested_precision)
    dtype = torch.bfloat16 if precision == 'bf16' else torch.float16
    print(f'Qwen LoRA: {torch.cuda.get_device_name()}, {precision.upper()}', flush=True)
    settings = job['training']
    set_seed(settings['seed'])
    tokenizer = AutoTokenizer.from_pretrained(job['model_id'], revision=job['model_revision'])
    if tokenizer.eos_token_id is None or tokenizer.pad_token_id is None:
        raise InputError('Qwen tokenizer must define EOS and padding tokens')
    data = {split: [tokenize_row(tokenizer, turns, settings) for turns in rows] for split, rows in splits.items()}
    model = AutoModelForImageTextToText.from_pretrained(job['model_id'], revision=job['model_revision'],
                                                      dtype=dtype, device_map={'': 0})
    target_modules = [name for name, module in model.named_modules() if '.language_model.' in name
                      and name.endswith(('.q_proj', '.v_proj')) and isinstance(module, torch.nn.Linear)]
    if not target_modules:
        raise InputError('Pinned Qwen model has no matching text attention projections')
    model = get_peft_model(model, LoraConfig(r=settings['rank'], lora_alpha=settings['rank'], lora_dropout=0,
                                           bias='none', target_modules=target_modules, task_type='CAUSAL_LM'))
    model.config.use_cache = False

    def collate(batch):
        size = max(len(row['input_ids']) for row in batch)
        input_ids, labels, masks = [], [], []
        for row in batch:
            length = len(row['input_ids'])
            pad = size - length
            input_ids.append(row['input_ids'] + [tokenizer.pad_token_id] * pad)
            labels.append(row['labels'] + [-100] * pad)
            masks.append([1] * length + [0] * pad)
        return {name: torch.tensor(values) for name, values in
                (('input_ids', input_ids), ('labels', labels), ('attention_mask', masks))}

    output.mkdir(mode=0o700)
    training_args = TrainingArguments(
        output_dir=str(output / 'checkpoints'), seed=settings['seed'],
        per_device_train_batch_size=1, per_device_eval_batch_size=1, gradient_accumulation_steps=8,
        gradient_checkpointing=True, gradient_checkpointing_kwargs={'use_reentrant': False},
        num_train_epochs=1, max_steps=2 if demo else -1, learning_rate=2e-4,
        bf16=precision == 'bf16', fp16=precision == 'fp16',
        optim='adamw_torch', save_strategy='no', report_to=[], remove_unused_columns=False, label_names=['labels'],
    )
    trainer = Trainer(model=model, args=training_args, train_dataset=data['train'], eval_dataset=data['validation'],
                      data_collator=collate)
    training = trainer.train().metrics
    validation = trainer.evaluate()
    if not math.isfinite(validation['eval_loss']):
        raise InputError('Qwen validation loss is non-finite. Check the precision and training data')
    model.save_pretrained(output / 'adapter', safe_serialization=True)
    tokenizer.save_pretrained(output / 'tokenizer')
    write_json(output / 'training-report.json', {'job': job, 'torch': torch.__version__,
               'transformers': transformers.__version__, 'peft': peft.__version__, 'gpu': torch.cuda.get_device_name(),
               'precision': precision, 'demo': demo, 'target_modules': target_modules,
               'training': training, 'validation': validation,
               'adapter_sha256': sha256(output / 'adapter' / 'adapter_model.safetensors')})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--job', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--precision', choices=('auto', 'bf16', 'fp16'), default='bf16')
    parser.add_argument('--check-only', action='store_true')
    pilot = parser.add_mutually_exclusive_group()
    pilot.add_argument('--demo', action='store_true', help='train a pilot adapter for two optimizer steps')
    pilot.add_argument('--experimental', action='store_true', help='train one epoch on a pilot job')
    args = parser.parse_args()
    try:
        job, splits = load_job(args.job)
        if args.check_only:
            print(json.dumps({'scope': job['scope'], 'targets_met': job['targets_met'],
                              'rows': {split: len(rows) for split, rows in splits.items()}}))
            return
        if args.output is None or args.output.exists():
            raise InputError('Choose a new output directory for Qwen LoRA')
        if args.demo or args.experimental:
            if job['scope'] != 'PILOT' or job['targets_met'] is not False:
                raise InputError('Experimental and demo modes require a pilot job')
            if args.demo:
                splits = {'train': splits['train'][:16], 'validation': splits['validation'][:4]}
        elif job['scope'] != 'QUALIFIED_DATA' or job['targets_met'] is not True:
            raise InputError('An eligible Qwen job with verified labels is needed for training')
        train(job, splits, args.output, args.precision, demo=args.demo)
    except (InputError, KeyError, ValueError, TypeError, OSError, ImportError) as error:
        parser.exit(2, f'Qwen training: {error}\n')


if __name__ == '__main__':
    main()
