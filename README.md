![Current Release](https://img.shields.io/github/release/mtrab/stromligning/all.svg?style=plastic)
![Github All Releases](https://img.shields.io/github/downloads/mtrab/stromligning/total.svg?style=plastic)
[![Listed in the Home Assistant Marketplace](https://img.shields.io/badge/Marketplace-Listed-41BDF5.svg?style=plastic)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=MTrab&repository=stromligning&category=integration)


<a href="https://www.buymeacoffee.com/mtrab" target="_blank"><img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" alt="Buy Me A Coffee" style="height: 41px !important;width: 174px !important;box-shadow: 0px 3px 2px 0px rgba(190, 190, 190, 0.5) !important;-webkit-box-shadow: 0px 3px 2px 0px rgba(190, 190, 190, 0.5) !important;" ></a>

Stromligning for Home Assistant integrates Day Ahead spotprices for electricity, from the Stromligning API.

The integration automatically recognises tariff settings from the Home Assistant home location coordinates and allows you to select your electricity vendor.

Requires Home Assistant 2024.12.0 or newer.

## Table of Content

[**Installation**](#installation)

[**Setup**](#setup)

[**Daily prices in Nord Pool format**](#daily-prices-in-nord-pool-format)

[**Use the custom template to show the next x cheapest hours**](#use-the-custom-template-to-show-the-next-x-cheapest-hours)


## Installation:

### Option 1 (easy) - Marketplace

Requires Home Assistant 2026.11 or later.

* Open **Settings > Marketplace** and search for **Strømligning**, or use the button below.
* Install the integration and restart Home Assistant.

[![Open Strømligning in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=MTrab&repository=stromligning&category=integration)

### Option 2 - Manual installation:

*   Download the latest release.
*   Unpack the release and copy the custom\_components/stromligning directory into the custom\_components directory of your Home Assistant installation.
*   Restart Home Assistant.

## Setup

My Home Assistant shortcut:

[![](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=stromligning)

Or go to Home Assistant > Settings > Integrations

Add "Stromligning" integration _(If it doesn't show, try CTRL+F5 to force a refresh of the page)_

The device's model field shows the electricity agreement name, price interval,
and forecast setting, for example `Provider - Product (1h, forecasts disabled)`.
These details update when options change. Device names, integration titles,
and entity IDs do not include the agreement or settings. Existing names and
entity IDs are preserved.

### API key (optional)

You can enter a personal API key from
[stromligning.dk/bruger/api-noegler](https://stromligning.dk/bruger/api-noegler)
during setup or in the integration options. With a key, the API counts its rate
limits per key instead of per IP address. Leave the field empty to use the API
without a key. If the API rejects the saved key, Home Assistant asks for a new
one; leaving that field empty also continues without a key. The key is stored in
the config entry and is never logged.

## Daily prices in Nord Pool format

Select "Add daily prices in Nord Pool format" during setup or in the integration
options. The setting is off by default. Both sensors combine the existing prices
for today and tomorrow for cards and automations that use Nord Pool attributes.
Their state is the current total price in DKK/kWh.

- `daily_prices` includes VAT in its state and price lists.
- `daily_prices_ex_vat` excludes VAT from its state and price lists. Enable this
  sensor in the entity settings if needed.

Both sensors use the same price attributes and forecast rules.

- `today` and `tomorrow` list prices in chronological order at the configured
  resolution (hourly or 15 minutes).
- `raw_today` and `raw_tomorrow` list the same prices as Nord Pool-style
  intervals with `start`, `end`, and `value`.
- `tomorrow_valid` is true once a complete day of published prices is available.
- `forecast_data` is true when tomorrow's list includes forecast prices.
  With forecasts enabled, the sensor can show these prices until the next
  successful fetch of published prices. The lists for tomorrow are empty when
  neither published prices nor an enabled forecast is available.

## Spot price forecasts

Enable forecasts in the integration options to create `forecasts_spotprice_vat`
and `forecasts_spotprice_ex_vat`. The VAT-exclusive sensor is disabled by default;
enable it in the entity settings if needed.

Like the existing forecast sensors, their state is the last successful update
time. Their `prices` attribute contains intervals with `price`, `start`, and
`end`. Here, `price` is the electricity spot price in DKK/kWh, including or
excluding VAT. Tariffs, taxes, and supplier surcharges are excluded.

The sensors use the same forecast periods as `forecasts_vat` and
`forecasts_ex_vat`, starting the day after tomorrow. An empty forecast produces
an empty `prices` list.

For an EMHASS price list, use the VAT-exclusive sensor's `price` values:

```jinja
{{ state_attr('sensor.stromligning_forecasts_spotprice_ex_vat', 'prices')
   | map(attribute='price') | list }}
```

Replace the entity ID with the one from your installation and select the periods
required by your EMHASS configuration.

## Sale prices for surplus production

Enable "Include sale prices for surplus production" in the integration options
to create `production_price_vat` and `production_price_ex_vat`, for example for
solar panels. The VAT-exclusive sensor is disabled by default.

The state is the current sale price: the spot price, which carries no VAT, less
the production tariffs from Energinet and your grid supplier. In
`production_price_vat` the deducted tariffs include VAT; in
`production_price_ex_vat` they do not. The `prices` attribute lists today's
periods in the selected resolution. Prices come from the API's
`/prices/production` endpoint for the grid supplier at Home Assistant's home
location, which is one extra request per update. The setting is off by default.
If sale prices are temporarily unavailable, the integration retries them and
continues updating consumption prices. The sale price sensors use cached values
only while they cover the current period.

## Use the custom template to show the next x cheapest hours

Copy the `custom_templates/FindCheapestPeriod.jinja` to the `custom_templates` directory in your config folder (if it doesn't exist then create the folder)
Reload Home Assistant and use the Jinja template by inserting the example below in a template sensor helper

```
{% from 'FindCheapestPeriod.jinja' import FindCheapestPeriod%}
{% set earliestStartTime = now() %}
{% set latestStartTime = now() + timedelta(days=2) %}
{% set periodLength = timedelta(hours=3) %}
{{ FindCheapestPeriod(earliestStartTime , latestStartTime , periodLength, false) }}
```

This will result in a sensor showing the cheapest 3 hours within the known prices

### Fixed-price agreements

Some fixed prices are the same for every customer and change each period, such as
a monthly or quarterly price. Strømligning knows these, so they need no setup:
the sensors follow the price of each period.

Other fixed-price products lock the price when the agreement is made, so each
customer has their own. These have an extra setup step for your agreed
electricity price in kr/kWh including VAT. Enter only the electricity price,
without grid tariffs, taxes or subscription fees. The API calculates tariffs and
taxes separately.

The integration does not use the product's current advertised price as your
agreement price. Change the saved price under the integration's **Configure**
settings when your agreement changes. Selecting another product with a price
locked at signup requires entering its price; selecting any other product
removes the saved fixed price.

Existing entries for a price locked at signup without a saved price show a repair notification
with instructions for entering it under **Configure**.
