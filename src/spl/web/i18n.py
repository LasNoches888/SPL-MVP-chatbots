"""Локализация интерфейса Control Desk.

Русский — язык по умолчанию, английский включается переключателем в боковом меню
(`?lang=en`, дальше запоминается cookie). Ключом перевода служит исходная русская строка,
поэтому шаблоны читаются как обычно: `{{ tr('Обзор') }}`.
"""

LANGS = ('ru', 'en')
DEFAULT_LANG = 'ru'
COOKIE = 'spl-desk-lang'

VIEWS = {
    'ru': {'overview': 'Обзор', 'events': 'События', 'reviews': 'Ручные проверки', 'health': 'Состояние', 'profile': 'Профиль'},
    'en': {'overview': 'Overview', 'events': 'Events', 'reviews': 'Manual reviews', 'health': 'Health', 'profile': 'Profile'},
}

STATE_LABELS = {
    'ru': {'PENDING': 'Ожидает оператора', 'APPROVED_PENDING_VALIDATION': 'Ожидает повторной проверки',
           'REJECTED': 'Отклонено', 'EXPIRED': 'Срок истёк', 'CANCELLED': 'Отменено',
           'RESOLVED': 'Проверка завершена'},
    'en': {'PENDING': 'Waiting for operator', 'APPROVED_PENDING_VALIDATION': 'Waiting for re-check',
           'REJECTED': 'Rejected', 'EXPIRED': 'Expired', 'CANCELLED': 'Cancelled', 'RESOLVED': 'Review finished'},
}

OPERATION_LABELS = {
    'ru': {'tool_call': 'Вызов инструмента', 'input': 'Проверка входа',
           'tool_result': 'Проверка результата инструмента', 'output': 'Проверка ответа'},
    'en': {'tool_call': 'Tool call', 'input': 'Input check',
           'tool_result': 'Tool result check', 'output': 'Output check'},
}

EN = {
    'Результат инструмента': 'Tool result',
    'При расхождении D1 и Qwen по категории SECRET решение принимает оператор.': 'When D1 and Qwen disagree on an isolated SECRET finding, an operator reviews the operation.',
    'Срок истёк': 'Expired',
    'Недостаточно данных': 'Insufficient data',
    'К обзору': 'Back to overview',
    'Осталось': 'Time left',
    'Обновить': 'Refresh',
    'за сутки': 'last 24 hours',
    'за неделю': 'last 7 days',
    'Решения за сутки': 'Decisions in 24 hours',
    'Решения за неделю': 'Decisions in 7 days',
    'Разрешено': 'Allowed',
    'На проверку': 'Sent to review',
    'Заблокировано': 'Blocked',
    'К очереди': 'Open queue',
    'По сроку': 'By expiry',
    'Риск': 'Risk',
    'История проверок': 'Review history',
    'Ближайшая проверка': 'Next review',
    'Открыть проверку': 'Open review',
    'Нет срочных задач': 'No pending tasks',
    'Новые запросы на проверку появятся здесь.': 'New reviews will appear here.',
    'Параметры проверки': 'Review settings',
    'В журнал': 'Event log',
    'Порог BLOCK': 'BLOCK threshold',
    'мин': 'min',
    'Последние сигналы моделей за 100 решений.': 'Latest model signals from the last 100 decisions.',
    'Qwen не подтвердила сигнал D1 о разглашении секрета. Проверьте операцию вручную.':
        'Qwen did not confirm the D1 secret disclosure alert. Review this operation manually.',
    # общие элементы
    'Консоль безопасности': 'Security console',
    'К содержанию': 'Skip to content',
    'Консоль': 'Console',
    'Язык': 'Language',
    'Администратор': 'Administrator',
    'Оператор': 'Operator',
    'Светлая тема': 'Light theme',
    'Выйти': 'Sign out',
    # вход и ошибки
    'Вход': 'Sign in',
    'Учётная запись': 'Account',
    'Пароль': 'Password',
    'Войти': 'Sign in',
    'Команда не сохранена': 'Command was not saved',
    'Обновите страницу перед повторной попыткой.': 'Reload the page before trying again.',
    # обзор
    'Обзор': 'Overview',
    'Период': 'Range',
    '24 часа': '24 hours',
    '7 дней': '7 days',
    'Защита': 'Protection',
    'Не измерено': 'Not measured',
    'Проверяется в сигналах операций': 'Checked in operation signals',
    'Недоступен': 'Unavailable',
    'На связи': 'Online',
    'с': 's',
    'с назад': 's ago',
    'мс': 'ms',
    'Политика': 'Policy',
    'Аудит': 'Audit',
    'Открытые проверки': 'Open reviews',
    'в работе': 'in progress',
    'старейшая': 'oldest',
    'Срок действия учитывается по серверному времени.': 'Expiry is evaluated by server time.',
    'Подтверждения ALLOW': 'ALLOW acknowledgements',
    'ACK получен': 'ACK received',
    'ACK не получен': 'No ACK received',
    'За период нет решений ALLOW.': 'No ALLOW decisions in this range.',
    'Последние решения': 'Latest decisions',
    'Динамика решений': 'Decision trend',
    'Количество решений за период': 'Decisions per range',
    'Значения UTC': 'UTC values',
    'За период нет решений.': 'No decisions in this range.',
    # таблица решений
    'Журнал решений': 'Decision log',
    'Время UTC': 'Time UTC',
    'Событие': 'Event',
    'Решение': 'Decision',
    'Применение': 'Enforcement',
    'Исполнение': 'Execution',
    'Нет подходящих записей.': 'No matching records.',
    'ACK не получен.': 'No ACK received.',
    # события
    'События': 'Events',
    'Тип': 'Kind',
    'Все': 'All',
    'Фаза': 'Phase',
    'Порядок': 'Sort',
    'Сначала новые': 'Newest first',
    'Сначала старые': 'Oldest first',
    'Точный ID': 'Exact ID',
    'Применить фильтр': 'Apply filter',
    # карточка события
    'Карточка события': 'Event card',
    'Корреляция': 'Correlation',
    'Операция': 'Operation',
    'Нет связи': 'No correlation',
    'Режим': 'Mode',
    'Открыть REVIEW': 'Open REVIEW',
    'Сигналы не измерены.': 'Signals were not measured.',
    'Подтверждения исполнения': 'Execution acknowledgements',
    # состояние
    'Состояние': 'Health',
    'Платформа': 'Platform',
    'Обслуживание REVIEW': 'REVIEW maintenance',
    'Клиент и модели': 'Client and models',
    'D1 / 4B': 'D1 / 4B',
    'Сигналы безопасности': 'Security signals',
    'Сигналов пока нет.': 'No signals yet.',
    # профиль
    'Профиль': 'Profile',
    'Активная версия': 'Active version',
    'политика': 'policy',
    'Активные настройки': 'Active settings',
    'Инструменты': 'Tools',
    'Получатели': 'Recipients',
    'Нет': 'None',
    'Порог REVIEW': 'REVIEW threshold',
    'Срок REVIEW': 'REVIEW lifetime',
    'Попытка / операция': 'Attempt / operation',
    'Версия политики': 'Policy version',
    'Инструменты через пробел': 'Tools separated by spaces',
    'Получатели через пробел': 'Recipients separated by spaces',
    'Порог': 'Threshold',
    'Срок REVIEW в секундах': 'REVIEW lifetime in seconds',
    'Основание': 'Reason',
    'Выберите код': 'Choose a code',
    'Подтверждаю новую версию': 'I confirm the new version',
    'Создать версию': 'Create version',
    'История версий': 'Version history',
  'Профили сервисов': 'Service profiles',
  'активный': 'active',
    'История пуста.': 'History is empty.',
    # пагинация
    'Страницы': 'Pages',
    'Назад': 'Previous',
    'Страница': 'Page',
    'Далее': 'Next',
    # ручные проверки
    'Очередь REVIEW': 'REVIEW queue',
    'Очередь': 'Queue',
    'Применить': 'Apply',
    'В очереди нет записей.': 'The queue is empty.',
    'Сведения о проверке': 'Review details',
    'Срок': 'Expires',
    'Версия': 'Version',
    'Планируемая операция': 'Planned operation',
    'ID операции': 'Operation ID',
    'рев.': 'rev.',
    'Инструмент и получатель': 'Tool and recipient',
    'Не подтверждено': 'Not confirmed',
    'Данные': 'Data',
    'объём не измерен': 'size not measured',
    'Исходный текст скрыт.': 'Source text is hidden.',
    'Почему открыта проверка': 'Why the review was opened',
    'оценка риска': 'risk score',
    'профиль': 'profile',
    'Проверки': 'Checks',
    'Проверка': 'Check',
    'Результат': 'Result',
    'История и результат': 'History and result',
    'История': 'History',
    'Операция принята': 'Operation accepted',
    'Политика вернула REVIEW': 'Policy returned REVIEW',
    'Команда оператора ожидается': 'Waiting for an operator command',
    'Снимок C4': 'C4 snapshot',
    'Наличие сейчас не подтверждено.': 'Presence is not confirmed now.',
    'Решение и исполнение': 'Decision and execution',
    'Итоговое решение': 'Final decision',
    'Ожидается': 'Pending',
    'Нет нового решения': 'No new decision',
    'Получен': 'Received',
    'Не получен': 'Not received',
    'Команда не сохранена. Срок, права или версия проверки изменились. Проверьте текущее состояние.':
        'Command was not saved. The deadline, permissions or review version changed. Check the current state.',
    'После команды «На повторную проверку» требуется новое решение K5. Исполнение остаётся заблокированным.':
        'After “Send for re-check” a new K5 decision is required. Execution stays blocked.',
    'Основание команды': 'Command reason',
    'Подтверждаю, что рассмотрел операцию': 'I confirm that I reviewed the operation',
    'Отклонить': 'Reject',
    'На повторную проверку': 'Send for re-check',
    'Команды для этого состояния недоступны.': 'Commands are not available in this state.',
    'Команды недоступны. Проверьте права, версию профиля и состояние операции.':
        'Commands are unavailable. Check permissions, profile version and operation state.',
    'Ручные проверки': 'Manual reviews',
    'Выберите проверку в очереди.': 'Select a review in the queue.',
}


def normalize(value):
    """Возвращает поддерживаемый код языка или None."""
    return value if value in LANGS else None


def lang_from(request, value=''):
    """Язык запроса: явный параметр, затем ?lang=, cookie, затем язык по умолчанию."""
    chosen = normalize(value) or normalize(request.query_params.get('lang', ''))
    if chosen:
        return chosen
    return normalize(request.cookies.get(COOKIE, '')) or DEFAULT_LANG


def tr(lang):
    """Возвращает функцию перевода для языка; неизвестная строка остаётся как есть."""
    def translate(text):
        if lang == 'en':
            return EN.get(text, text)
        return text
    return translate
