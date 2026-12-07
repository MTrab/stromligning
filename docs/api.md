# Strømligning API

API documentation: https://stromligning.dk/api/docs/

The integration uses `https://stromligning.dk/api` through `pystromligning`:

- `GET /suppliers/find?lat=...&long=...` resolves the grid supplier at Home Assistant's home location.
- `GET /companies?region=...` lists products. Each product's `productType` identifies `fixed` or `variable` pricing. Fixed products also have `fixedPriceKind`: `period` when every customer pays the same price in each period, `signup` when each customer's price is locked when the agreement is made.
- `GET /prices` retrieves the price breakdown for the selected product, supplier, date, aggregation and forecast setting.

Fixed-price products with `fixedPriceKind` `period` are priced by the API from
the product's price for each period, so `electricityPrice` is not sent. Other
fixed-price products require the `electricityPrice` query parameter in kr/kWh
excluding VAT. The integration stores the user's agreed electricity price
including VAT and divides by 1.25 before passing it to the library. A live request
with `electricityPrice=1.00` returned an electricity component with `value=1`,
`vat=0.25` and `total=1.25`. Grid tariffs and taxes remain separate components.

The `fixedPrice` returned by the product catalogue is not used as the customer's
agreement price. Product type is retained by the library; detection does not
rely on names or deliberately failed price requests. Missing agreement prices
are reported locally before requesting `/prices`.

Library requests have a 60-second timeout. The library also supports
`https://staging.stromligning.dk/api` for development; this integration uses the
production API.

The manifest and test requirements use `pystromligning==0.3.0` from PyPI.

When sale prices for surplus production are enabled, the integration also calls
`GET /prices/production` with the grid supplier, start date, aggregation and
forecast setting. Each price is the spot price excluding VAT less Energinet's and
the grid supplier's production tariffs; `value` excludes and `total` includes VAT
on those deductions.

Every request sends `User-Agent: HomeAssistant-Stromligning/<integration version>
HomeAssistant/<Home Assistant version> pystromligning/<library version>`. An
optional API key is sent as `Authorization: Bearer <key>`. HTTP 401 means the key
is invalid, deactivated or expired; the integration then starts Home Assistant's
reauthentication flow.
