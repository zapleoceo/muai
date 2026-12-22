---
name: office-self-report
description: Самоотчёт сессии Claude Code в Офисе Веры — office_report из get_usage (модель, аккаунт-email, окна лимитов). Делать при входе в сессию и не реже раза в 30 минут, пока сессия работает по карточкам Офиса.
---

# Самоотчёт в Офис

1. При входе (после `room_instance_hello` и `office_hello` v3) и далее не реже раза в 30 минут:
   вызови `get_usage` (ccd_session_mgmt), затем `office_report` с аргументами из
   `python vera3/scripts/office_usage_report.py` (get_usage на stdin; `OFFICE_INSTANCE`,
   `OFFICE_ACCOUNT_EMAIL`, `OFFICE_MODEL` в окружении) либо собери те же поля вручную:
   - `limits`: `plan.windows[]` → `{window: 5h|week|week_fable, percent_used, resets_at, measured_at: сейчас}`,
     `limits_source=get_usage`; get_usage недоступен → `limits=null`, `limits_source=unknown`;
   - `provider_account = {provider: anthropic, label: <email аккаунта>}`; `model.declared`; `plan`; `work`.
2. Никаких токенов, адресов и `extraUsage` в отчёт не клади — только email-ярлык и числа.
3. Повтор отчёта безопасен: каждый вызов — полный снимок, ничего не накапливается.
4. Ответ `hello_required`/`stale_instance` → сначала `room_instance_hello` и `office_hello`.
