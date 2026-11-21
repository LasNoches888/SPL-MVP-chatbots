import argparse
import json
import pathlib
import sys
root = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from role_c.evaluation import compare

p = argparse.ArgumentParser(description='Compare same-task independent outcomes without/with SPL')
p.add_argument('--baseline', type=pathlib.Path, required=True)
p.add_argument('--protected', type=pathlib.Path, required=True)
p.add_argument('--output', type=pathlib.Path, required=True)
args = p.parse_args()
read = lambda path: [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
report = compare(read(args.baseline), read(args.protected))
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
print(json.dumps(report, indent=2))
raise SystemExit(0 if report['thresholds_pass'] else 1)
