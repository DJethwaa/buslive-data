# buslive-data

TfL's published bus schedules, as one small JSON file per route. Used by the BusLive apps.

TfL's own files (<https://ibus.data.tfl.gov.uk/>) cover all of London in about 140 MB of zipped XML. `build.py` turns them into files of about 5 to 40 KB each. A GitHub Action rebuilds them every morning and whenever TfL brings out a new version. Trips without passengers are left out.

- `https://djethwaa.github.io/buslive-data/v1/current.json`: the versions available
- `https://djethwaa.github.io/buslive-data/v1/<base version>/<ROUTE>.json`: one route
- `https://djethwaa.github.io/buslive-data/v1/vehicles.json`: registration to fleet number and operator
- `https://djethwaa.github.io/buslive-data/v1/usual.json`: the kinds of bus each route normally has, from several looks a day at TfL's live arrivals (`seen/`). A route is listed once it has 10 days of them

## Matching a live bus

[TfL's live arrivals](https://api.tfl.gov.uk/swagger) give each bus a `baseVersion` and a `tripId`. Open the route file in the folder named by `baseVersion`, then find the journey whose first number is `tripId`.

## File layout

| Key | Each entry |
|---|---|
| `lines` | TfL's internal line numbers, used as `LineRef` in the Bus Open Data Service |
| `stops` | NaPTAN code, SMS code, name, stop letter, latitude, longitude, stop area |
| `columns` | stops side by side for a line diagram: outbound position in `stops`, inbound position in `stops`, -1 for none |
| `patterns` | direction (1 outbound, 2 inbound), positions in `stops`, destination |
| `profiles` | seconds from the journey's start to the first stop, then from each stop to the next |
| `operators` | operator name |
| `calendars` | the dates a block runs |
| `blocks` | block number, running number, position in `operators`, position in `calendars` |
| `journeys` | journey number, position in `patterns`, position in `blocks`, trip number, start in seconds after midnight, position in `profiles` |

Times are London local time on the operating day, so 28:45 is 04:45 the next morning. Night journeys of a 24-hour route are in the same file as its day journeys.

## Run it

    python3 build.py --out public

Python 3.9 or later, nothing to install.

## Licence

Powered by TfL Open Data. Contains OS data © Crown copyright and database rights 2016 and Geomni UK Map data © and database rights 2019. The data is used under [TfL's transport data terms](https://tfl.gov.uk/corporate/terms-and-conditions/transport-data-service). This project is not affiliated with Transport for London.
