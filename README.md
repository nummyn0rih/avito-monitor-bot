# Avito Monitor Bot

Маленький персональный бот: периодически опрашивает страницы поиска на Авито (по уже настроенным в браузере URL-ам с фильтрами) и присылает в Telegram уведомления о новых объявлениях.

## Быстрый старт

### 1. Зависимости

```bash
cd ~/projects/avito-monitor
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
# системные библиотеки для Chromium (нужен sudo, один раз):
sudo $(which python) -m playwright install-deps chromium
```

> **Почему headless-браузер?** Авито больше не отдаёт объявления в первичном HTML: страница поиска рендерится JS-ом уже после загрузки, а без браузера сайт отдаёт заглушку `data-marker="sitemap-page"`. Поэтому без Playwright (или аналога) парсинг не работает. На WSL это добавляет ~300 МБ и несколько системных .so-библиотек — разово.

### 2. Telegram-бот

1. В Telegram открой [@BotFather](https://t.me/BotFather), выполни `/newbot`, придумай имя и юзернейм. Сохрани выданный токен вида `123456:ABC-...`.
2. Найди созданного бота в поиске Telegram и напиши ему любое сообщение (`/start`). Без этого бот не сможет написать тебе первым.
3. Открой в браузере:

   ```
   https://api.telegram.org/bot<ТВОЙ_ТОКЕН>/getUpdates
   ```

   Найди в ответе `"chat":{"id":123456789,...}` — это твой `TELEGRAM_CHAT_ID`.

### 3. `.env`

```bash
cp .env.example .env
# вписать TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID
```

### 4. Поиски в `config.yaml`

1. Открой [avito.ru](https://www.avito.ru), выставь все нужные фильтры (категория, характеристики, диапазон цен, регион).
2. Когда результат выдачи тебя устраивает — скопируй URL из адресной строки.
3. Добавь в `config.yaml`:

   ```yaml
   poll_interval_seconds: 180   # ~3 минуты, можно увеличивать
   jitter_seconds: 60           # случайное дрожание, чтобы не долбить ровным тактом
   searches:
     - name: "Велосипед 29″ рама 18-20 до 60к"
       url: "https://www.avito.ru/rossiya/velosipedy?pmax=60000&..."
       chat_id: null            # null → из .env; можно подставить свой чат/канал
   ```

### 5. Первый запуск

Чтобы при старте в чат не прилетели 50 существующих объявлений — один раз «засеять» базу:

```bash
python main.py --seed
```

Проверка одного прохода (должен найти и попробовать отправить новые, если есть):

```bash
python main.py --once
```

Долгоживущий цикл — лучше под `tmux`, чтобы не завязываться на терминал:

```bash
tmux new -s avito
source venv/bin/activate
python main.py
# Ctrl+B D — отсоединиться; tmux attach -t avito — вернуться
```

## Как это устроено

- `avito_monitor/fetcher.py` — открывает URL поиска в headless-Chromium через Playwright, ждёт появления карточек `[data-marker="item"]` и вытаскивает из DOM `id`, заголовок, цену, ссылку, картинку и адрес.
- `avito_monitor/storage.py` — SQLite в `data/seen.sqlite`, таблица `seen(search_key, item_id)`. `search_key` — короткий md5 от URL, так что менять имя поиска в конфиге можно без сбрасывания истории (пока URL неизменен).
- `avito_monitor/notifier.py` — шлёт сообщения в Telegram через Bot API (`httpx`, без тяжёлых фреймворков). Если у объявления есть картинка — `sendPhoto`, иначе обычный текст.
- `avito_monitor/loop.py` — один проход = по каждому поиску по очереди: загрузить → diff с БД → уведомить → обновить БД. Между проходами `poll_interval_seconds ± jitter_seconds`.

На каждом проходе отправляется не больше 10 уведомлений на поиск (на случай, если Авито вдруг вывалил пачку старых объявлений).

## Команды бота в Telegram

В боевом режиме (`python main.py`, без `--once`/`--seed`) бот параллельно слушает свои команды от тебя (только от `TELEGRAM_CHAT_ID` из `.env`):

- `/status` — uptime процесса и для каждого поиска: когда был последний проход, сколько `found / new / notified`, последняя ошибка если была.
- `/last [N]` — последние N объявлений из кэша (без обращения к Авито), компактно: заголовок + цена + город + ссылка. По умолчанию 5, максимум 20.
- `/log [N]` — последние N строк из кольцевого буфера (200 строк) тех же логов, что и в stdout. По умолчанию 30, максимум 150.
- `/help` — список команд.

Команды зарегистрированы через `setMyCommands`, поэтому Telegram сам показывает меню при наборе `/`. После рестарта бота `/last` сначала вернёт «кэш пуст» — нужно дождаться первого прохода (≤ `poll_interval_seconds`).

## Если что-то ломается

- **`navigation timeout` / `Авито показал страницу-заглушку`** — Авито временно перестал пускать. Увеличь `poll_interval_seconds` (например, до 300–600), подожди 10–15 минут. Если капчу ловишь постоянно — попробуй запускать не headless (`AvitoFetcher(headless=False)` в `loop.py`) и решить капчу руками один раз; cookies сохранятся в профиле браузера.
- **`не нашёл карточки объявлений`** — либо Авито поменял вёрстку (селектор `[data-marker="item"]`), либо поиск реально ничего не нашёл. Открой URL в обычном браузере — если там есть объявления, присылай обновление селектора в `fetcher.py`.
- **`error while loading shared libraries: libnspr4.so`** — пропущен шаг `playwright install-deps chromium` (требует sudo).
- **Уведомления не приходят, хотя `new=N` в логе** — проверь, что написал боту `/start` (без этого Telegram блокирует первые сообщения от бота).

## Автозапуск (опционально)

`systemd` user-unit в `~/.config/systemd/user/avito-monitor.service`:

```ini
[Unit]
Description=Avito Monitor Bot

[Service]
Type=simple
WorkingDirectory=%h/projects/avito-monitor
ExecStart=%h/projects/avito-monitor/venv/bin/python main.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now avito-monitor
journalctl --user -u avito-monitor -f
```

В WSL для автостарта при входе в Windows нужно один раз выполнить `loginctl enable-linger $USER` — иначе сервис остановится при выходе из сеанса.
