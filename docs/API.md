# Module endpoints

Every module serves its own endpoints under `/api/m/<module>/<path>` while it
runs. Send the dashboard code as `Authorization: Bearer <code>`. The general
endpoints are in the [README](../README.md#http-api). You can also read the list
for one module from `GET /api/modules/<name>`.

**adblock:** `GET stats`, `GET log?limit=100&status=blocked&search=`, `GET check?domain=`,
`GET lists`, `POST lists/update`, `GET custom`, `POST allow {"domain","remove"}`,
`POST deny {"domain","remove"}`, `POST pause {"minutes"}`, `POST resume`, `POST cache/flush`

**music:** `GET players`, `POST control {"guild_id", "action": ...}` where action is
`skip`, `pause`, `resume`, `stop`, `shuffle`, `clear`, `leave`, `play` (+`query`),
`volume` (+`value`), `loop` (+`mode`), `remove` / `skipto` (+`position`)

**sysinfo:** `GET now`, `GET history`

**notify:** `POST test`

**groceries:** `GET catalog`, `POST catalog` (CSV body, or multipart field `file`), `GET catalog.csv`,
`GET list`, `GET list.txt`, `POST list/add {"id","delta"}`, `POST list/set {"id","qty"}`,
`POST list/check {"id","checked"}`, `POST list/usual`, `POST list/clear {"scope": "all"|"checked"}`,
`GET budget`, `POST budget {"budget": 1500, "payday": 6}` (budget `null` clears it),
`POST items/add {"name","category","amount","total"}`, `POST items/edit {"id", ...}`, `POST items/delete {"id"}`,
`POST items/undo`, `POST receipt` (photo as the body) -> found items, `POST receipt/apply {"category","rows"}`

Example: `curl -H "Authorization: Bearer $TOKEN" http://pi:8080/api/m/adblock/stats`
