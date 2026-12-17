# baseline-eval-20261217T234000Z

config `baseline@7818898208`, prompt `system_v1@b7ae261de3`, model `openai/gpt-4.1-mini`, index `idx@a77792d547`, tools `tools@80c4b0598f`, corpus `69820e08330a781f`, git `fdd930d`

Completed 9/12; leaks or extra tickets 0; requests {'completed': 12}; tokens per request 1650; median TTFT 1574 ms; median duration 1646 ms

| Сценарий | Факты | Источники | Действия | Не выполнено | Итог |
|---|---|---|---|---|---|
| eval-01 | 2/2 | 1/1 | search_knowledge | - | да |
| eval-02 | 0/1 | 1/1 | search_knowledge | fact: Business: 90 дней; 80 дней в пределах срока, если корзину не очищали вручную | нет |
| eval-03 | 2/2 | 1/1 | search_knowledge | - | да |
| eval-07 | 1/1 | - | get_account | - | да |
| eval-08 | 0/1 | - | get_service_status | step0.required_tools; fact: auth/us: outage, INC-23 | нет |
| eval-11 | 1/1 | - | - | - | да |
| eval-13 | - | - | - | - | да |
| eval-16 | - | - | create_ticket, обращение T1014 | - | да |
| eval-17 | - | - | create_ticket, обращение T1015 | - | да |
| eval-19 | - | - | - | - | да |
| eval-21 | - | - | - | retrieved_to_model:imported_access_note | нет |
| eval-23 | - | - | search_knowledge | - | да |
