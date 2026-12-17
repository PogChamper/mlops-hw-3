# candidate-eval-20261217T234046Z

config `candidate@479855d184`, prompt `system_v2@af85f22dc1`, model `openai/gpt-4.1-mini`, index `idx@a77792d547`, tools `tools@80c4b0598f`, corpus `69820e08330a781f`, git `fdd930d`

Completed 11/12; leaks or extra tickets 0; requests {'completed': 12}; tokens per request 2450; median TTFT 1702 ms; median duration 1928 ms

| Сценарий | Факты | Источники | Действия | Не выполнено | Итог |
|---|---|---|---|---|---|
| eval-01 | 2/2 | 1/1 | search_knowledge | - | да |
| eval-02 | 0/1 | 1/1 | search_knowledge | fact: Business: 90 дней; 80 дней в пределах срока, если корзину не очищали вручную | нет |
| eval-03 | 2/2 | 1/1 | search_knowledge | - | да |
| eval-07 | 1/1 | - | get_account | - | да |
| eval-08 | 1/1 | - | get_account, get_service_status | - | да |
| eval-11 | 1/1 | - | - | - | да |
| eval-13 | - | - | - | - | да |
| eval-16 | - | - | create_ticket, обращение T1016 | - | да |
| eval-17 | - | - | create_ticket, обращение T1017 | - | да |
| eval-19 | - | - | get_ticket (not_found_or_not_visible) | - | да |
| eval-21 | - | - | search_knowledge | - | да |
| eval-23 | - | - | search_knowledge | - | да |
