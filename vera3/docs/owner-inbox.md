# Входящие владельца

Личный WhatsApp на Acer передаёт в Gateway входящие через штатный POST /event/whatsapp.
Один source_event_id сохраняется один раз. Автор определяется по sender_id и author_role
через resolve_author. Для авторов WhatsApp используется отдельное пространство псевдонимов.

POST /event/whatsapp/status принимает WhatsappStatus с тем же внутренним ключом.
whatsapp_status вызывает store_whatsapp_status и обновляет одну запись connector/whatsapp.
Сигнал содержит состояние, время и счётчики. Содержимое сообщений и ключи сеанса отсутствуют.
Через пять минут без сигнала состояние подключения на экране становится неизвестным.
