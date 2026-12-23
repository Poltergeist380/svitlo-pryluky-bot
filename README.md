# 💡 Svitlo Pryluky Bot (Чернігівобленерго • Черга 6.2 + Smart Life)

Автономний 24/7 Telegram-бот на **GitHub Actions**, який поєднує:
1. **Графіки відключень АТ «Чернігівобленерго» (Прилуки, черга 6.2)** — з двох незалежних відкритих JSON-дзеркал (`outage-data-ua` + `OE_OUTAGE_DATA`).
2. **Реальний моніторинг світла вдома** через вашу смарт-розетку **Smart Life (Tuya Cloud)** — з фіксацією тривалості відключення, напруги (якщо розетка підтримує) та порівнянням із графіком (планове vs екстрене).

## Що вміє бот

- **🔴 / 🟢 Реальний статус вдома:** сповіщає, коли світло реально зникло або з'явилось, скільки воно тривало та коли очікується за графіком.
- **⏳ Попередження за 15–30 хв:** нагадує перед початком відключення та перед плановим поверненням світла.
- **⚠️ Зміни графіка та графік на завтра:** одразу повідомляє, якщо черга `6.2` змінилася або з'явився графік на завтра (а також екстрені оголошення обленерго).
- **☀️ Ранкове зведення о 07:00:** щоденний графік і поточний стан розетки.
- **🤖 Команди в Telegram:** `/status`, `/schedule` (`/grafik`), `/help` (відповідає на наступному запуску, протягом 0–5 хв).

---

## Налаштування за 3 кроки

### Крок 1. Створіть Telegram-бота та дізнайтесь Chat ID
1. Напишіть [@BotFather](https://t.me/BotFather) → `/newbot` → задайте ім'я та username → скопіюйте **`TELEGRAM_BOT_TOKEN`**.
2. Натисніть **Start** у вашому новому боті (обов'язково, щоб бот міг вам писати).
3. Дізнайтесь свій **`TELEGRAM_CHAT_ID`** через [@userinfobot](https://t.me/userinfobot) (поле `Id`).

### Крок 2. Підключіть смарт-розетку Smart Life (Tuya Cloud)
> **Важливо:** смарт-розетка має бути увімкнена **напряму в розетку без ДБЖ / EcoFlow**, щоб при зникненні світла вона переходила в статус `offline` у хмарі Smart Life.
> *(Якщо хочете спершу запустити лише графіки, цей крок можна пропустити й додати секрети Tuya пізніше — бот усе одно працюватиме!)*

1. Зареєструйтесь безкоштовно на [iot.tuya.com](https://iot.tuya.com/) (Tuya Developer Platform).
2. Перейдіть у **Cloud → Development → Create Cloud Project**:
   - **Project Name:** `Svitlo Monitor`
   - **Industry:** `Smart Home`
   - **Development Method:** `Smart Home`
   - **Data Center:** оберіть **Central Europe Data Center** *(основний для України)*
3. На етапі **Authorize API Services** переконайтесь, що обрано **IoT Core** та **Authorization Token Management** (увімкнені за замовчуванням).
4. У відкритому проєкті перейдіть у вкладку **Devices → Link App Account → Add App Account**:
   - Відскануйте QR-код у додатку **Smart Life** на телефоні (*Профіль → іконка сканера у правому верхньому куті*).
   - Після прив'язки у вкладці **Devices → All Devices** з'явиться ваша розетка — скопіюйте її **Device ID** (`TUYA_DEVICE_ID`).
5. На вкладці **Overview** проєкту скопіюйте:
   - **Access ID / Client ID** → `TUYA_ACCESS_ID`
   - **Access Secret / Client Secret** → `TUYA_ACCESS_SECRET`

### Крок 3. Додайте секрети в GitHub та запустіть тест
У цьому репозиторії відкрийте **Settings → Secrets and variables → Actions → New repository secret** і додайте:

| Назва секрету | Обов'язковий | Опис |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Так | Токен бота від `@BotFather` |
| `TELEGRAM_CHAT_ID` | Так | Ваш Telegram Chat ID |
| `TUYA_ACCESS_ID` | Для розетки | Access ID з Tuya IoT Overview |
| `TUYA_ACCESS_SECRET` | Для розетки | Access Secret з Tuya IoT Overview |
| `TUYA_DEVICE_ID` | Для розетки | Device ID вашої смарт-розетки Smart Life |

Потім відкрийте вкладку **Actions → Svitlo Pryluky Monitor → Run workflow** — бот одразу надішле в Telegram повідомлення зі статусом розетки та графіком черги 6.2!

### Важливо про ліміт хвилин GitHub Actions
- На **приватному** репозиторії безкоштовний тариф GitHub дає **2 000 хвилин/місяць** на всі приватні репозиторії акаунта. Зараз у `.github/workflows/monitor.yml` стоїть інтервал `*/15 * * * *` (кожні 15 хв).
- Якщо на акаунті працює ще інший приватний бот (наприклад `crypto-sniper-bot`), можна або змінити розклад на `*/30 * * * *`, або перевести цей репозиторій у **Public** (*Settings → Change visibility*) — тоді GitHub Actions буде **повністю безлімітним**, можна поставити `*/5 * * * *`, а всі ваші **Secrets (токени й ключі Tuya/Telegram) залишаться повністю прихованими**.

---

## Локальне тестування

Бот працює на стандартній бібліотеці Python 3.12+ (без сторонніх залежностей):

```bash
python3 bot.py --dry-run
python3 -m unittest discover -s tests -v
```
