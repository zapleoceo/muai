# Сколько откатных копий образов хранить на сервис (решение владельца 27.12.2026).
# Единственное место с этим числом: его читают выкладка и vera3-prune. Только POSIX sh.
IMAGE_ROLLBACK_KEEP="${IMAGE_ROLLBACK_KEEP:-2}"
# Чужие для выкладки Веры репозитории, где часовая уборка снимает лишние копии. Только эти:
# демон общий, и по форме тега чужое от своего не отличить. Новый проект вписывают сюда сами.
IMAGE_PRUNE_REPOS="${IMAGE_PRUNE_REPOS:-academy-api aibroker-api aibroker-agent-worker aibroker-agent-opencode}"
