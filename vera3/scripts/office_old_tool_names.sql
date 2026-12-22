-- office_old_tool_names.sql: кто за последние 7 дней звал прежние имена инструментов Офиса.
-- Пустой ответ значит, что прежние имена можно убирать. Журнал хранит 30 дней.
-- Список совпадает с vera_mcp/tool_names.py (NEW_NAMES), это держит тест.
--
-- Запуск:
--   docker exec -i vera3-postgres psql -U vera -d vera -f - < vera3/scripts/office_old_tool_names.sql
SELECT actor, tool, COUNT(*) AS calls, MAX(at) AS last_at
FROM mcp_request_log
WHERE rpc = 'tools/call' AND at > NOW() - INTERVAL '7 days'
  AND tool IN (
    'room_executor_register', 'room_instance_hello', 'room_rules_ack',
    'room_inbox', 'room_inbox_wait', 'room_ack', 'room_message_get', 'room_post',
    'room_task_open', 'room_task_next', 'room_task_claim', 'room_task_history',
    'room_tasks', 'room_task_inventory',
    'room_task_update', 'room_task_progress', 'room_task_state', 'room_task_wait',
    'room_task_release', 'room_task_cancel',
    'room_task_ask', 'room_task_answer_ack', 'room_task_questions', 'room_inbox_event')
GROUP BY actor, tool
ORDER BY calls DESC;
