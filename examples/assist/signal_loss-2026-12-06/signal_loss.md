# signal_loss, the night of 2026-12-06

**What the pages show:** all six item pages (three shown) carry a schema.org Product JSON-LD block with name, sku, brand, image, price, priceCurrency and availability. The same values are also in the markup: `h1.buy__title`, `.buy__sku` (the text before "·"), `.buy__price` ("$128") and `[data-pdp]` with `data-title`, `data-price` and a relative `data-img`.

**What no longer matches:** `parse()` was a stub returning `[]`, hence 0% parse rate. The fetch plan is unchanged: item URLs match `ITEM` and the links come from the shop page.

**Field decisions:**
- **Category:** nowhere on the page. The breadcrumb "Drop 07" is a drop name, not a category, so it stays `None`.
- **Brand:** read only from JSON-LD.
- **Availability:** from the JSON-LD offer, which says `PreOrder` on these pages. I pass it through `availability()` and take whatever it returns. The "Off air / sold-out" text is script-driven and not used.
- **Image:** `og:image` is a generic hero shot, so I skip it.

**Reparse:** reparsing the stored 2026-12-06 pages should fill all six item pages. There is no older layout to preserve. `PARSER_VERSION` goes to 1.

## Checks on the draft (static, nothing was run)

- none: the module has the required names and imports only the standard library and harvest helpers.

## Next

```sh
harvest reparse signal_loss --since 2026-12-06 --module examples/assist/signal_loss-2026-12-06/signal_loss.py
```

claude-sonnet-5-5, 42,016 tokens in, 2,619 out, $0.1102. Pages shown: https://isaiahbjork.github.io/signal-loss/products/dead-air-hoodie.html, https://isaiahbjork.github.io/signal-loss/products/test-pattern-tee.html, https://isaiahbjork.github.io/signal-loss/products/off-air-work-jacket.html.
