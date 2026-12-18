# Console closure counts

`tasks_repo.board_rows` reads the queue and the completed tasks updated within the reporting window in one statement; the window part does not apply the archive display limit.

`tasks_board.load_board` applies the existing task-state and voice-delivery rules to that window (`Board.recent_done`). The console uses these results for its 24-hour totals and area filters. The archive list remains bounded separately.
