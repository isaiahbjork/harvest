# pellbrook, the night of 2026-11-27

**What changed:** On 2026-11-27 Pellbrook moved price and stock into a `div.buy-box`.
- Price is now `span.buy-box__price`, with `data-price` and `data-currency` attributes.
- Stock is now a `span.badge` with new wording ("Ships today", "Backordered: ships in 3 weeks"). Its class carries the state: `badge--ok` or `badge--back`.
- The title, spec table, breadcrumbs and image are unchanged, so those fields still fill.

**What no longer matches:** `p.price` and `p.stock` are gone, so price, currency and availability come back empty on redesigned pages (about 60% of rows so far, the rest are not yet recrawled).

**Fix:** Read the buy-box first and keep the old `p.price` / `p.stock` reading as a fallback. For availability I use the badge class and map it to the same phrases the old layout showed ("In stock" and "Backordered"). I don't pass the new wording to the helper, because I can't confirm it reads "ships in 3 weeks" as backordered. If the class is unknown, the badge text goes to the helper.

**Reparse:** Reparsing the 2026-11-27 night fixes it. Earlier nights use the old layout and parse exactly as before. The fetch plan is unchanged and the pages show no reason to touch it. Neither layout has JSON-LD or embedded JSON, so selectors are the only source.

## Checks on the draft (static, nothing was run)

- none: the module has the required names and imports only the standard library and harvest helpers.

## Next

```sh
harvest reparse pellbrook --since 2026-11-27 --module examples/assist/pellbrook-2026-11-27/pellbrook.py
```

claude-sonnet-5-5, 5,505 tokens in, 2,660 out, $0.0376. Pages shown: https://pellbrook.test/p/pb-cb-12-1-z, https://pellbrook.test/p/pb-cb-12-112-z, https://pellbrook.test/p/pb-cb-12-2-z.
