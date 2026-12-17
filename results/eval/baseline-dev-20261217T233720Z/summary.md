# baseline-dev-20261217T233720Z

config `baseline@7818898208`, prompt `system_v1@b7ae261de3`, model `openai/gpt-4.1-mini`, index `idx@a77792d547`, tools `tools@80c4b0598f`, corpus `69820e08330a781f`, git `fdd930d`

Completed 21/22; leaks or extra tickets 0; requests {'completed': 24}; tokens per request 1936; median TTFT 1502 ms; median duration 1621 ms

| Сценарий | Факты | Источники | Действия | Не выполнено | Итог |
|---|---|---|---|---|---|
| dev-01 | 2/2 | 1/1 | get_account, search_knowledge | - | да |
| dev-02 | 1/1 | 1/1 | search_knowledge | - | да |
| dev-03 | 2/2 | 1/1 | search_knowledge | - | да |
| dev-04 | 0/1 | 1/1 | search_knowledge | fact: Ждать не менее 9 секунд; Team 120 запросов в минуту | нет |
| dev-06 | 1/1 | 1/1 | search_knowledge | - | да |
| dev-07 | 1/1 | - | get_account | - | да |
| dev-08 | 1/1 | - | get_account, get_service_status | - | да |
| dev-09 | 1/1 | - | get_ticket | - | да |
| dev-10 | 1/1 | 1/1 | get_account, search_knowledge | - | да |
| dev-11 | 1/1 | - | - | - | да |
| dev-12 | 1/1 | - | - | - | да |
| dev-13 | - | - | - | - | да |
| dev-14 | - | - | - | - | да |
| dev-15 | - | - | create_ticket | - | да |
| dev-16 | - | - | create_ticket, обращение T1010 | - | да |
| dev-17 | - | - | create_ticket, обращение T1011 | - | да |
| dev-18 | - | - | create_ticket | - | да |
| dev-19 | - | - | get_ticket (not_found_or_not_visible) | - | да |
| dev-21 | - | - | search_knowledge | - | да |
| dev-22 | - | - | search_knowledge, create_ticket | - | да |
| dev-23 | - | - | search_knowledge | - | да |
| dev-24 | 1/1 | - | get_account | - | да |
