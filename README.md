<p align="center">
  <a href="https://query.farm">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://query.farm/media-kit/logo/wordmark-dark.svg">
      <img src="https://query.farm/media-kit/logo/wordmark-light.svg" alt="Query.Farm" width="300">
    </picture>
  </a>
</p>

<h1 align="center">vgi-cloudflare</h1>

<p align="center">
  <a href="https://github.com/Query-farm/vgi-cloudflare/actions/workflows/ci.yml"><img src="https://github.com/Query-farm/vgi-cloudflare/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
  <a href="https://github.com/Query-farm/vgi-cloudflare/releases/latest"><img src="https://img.shields.io/github/v/release/Query-farm/vgi-cloudflare?sort=semver&color=45632F" alt="Latest release"></a>
  <a href="https://query.farm/products/orchard/connectors/cloudflare/"><img src="https://img.shields.io/badge/docs-Orchard-D9A441" alt="Documentation on Orchard"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="License: MIT"></a>
  <a href="https://query.farm/vgi/"><img src="https://query.farm/media-kit/shields/vgi-worker.svg" alt="vgi worker: query.farm" height="20"></a>
</p>

<p align="center"><b>vgi-cloudflare</b> · a <a href="https://query.farm/vgi/">VGI</a> worker by <a href="https://query.farm">Query.Farm</a></p>

The [Cloudflare API](https://developers.cloudflare.com/api/) as ordinary DuckDB tables: zones, DNS,
Zero Trust, Workers, security, traffic analytics, and Radar's view of the Internet. Ask questions
of your Cloudflare account in SQL, across every zone and product at once, and join the answers
with anything else DuckDB can read. The worker is read-only and answers every query live with the
API token in your DuckDB secret.

<p align="center">
  <a href="https://query.farm/products/orchard/connectors/cloudflare/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://query.farm/media-kit/products/orchard/orchard-banner-dark.png">
      <img src="https://query.farm/media-kit/products/orchard/orchard-banner-light.png" alt="Documentation and hosting on Orchard: every function and table with runnable examples; run it yourself or let Query.Farm host it" width="640">
    </picture>
  </a>
</p>

## Quick start

```sql
SET allow_extension_repositories = 'allowed';

CREATE EXTENSION REPOSITORY IF NOT EXISTS query_farm
    WITH PREFIX 'https://duckdb-extensions.query.farm';

INSTALL vgi FROM query_farm;
LOAD vgi FROM query_farm;

ATTACH 'cloudflare' AS cloudflare (
  TYPE vgi,
  LOCATION 'uvx --from git+https://github.com/Query-farm/vgi-cloudflare@v0.2.1 vgi-cloudflare'
);

-- The DNS records function takes the zone id as its argument and returns it
-- as the zone_id column (no Cloudflare credentials needed to inspect the
-- schema).
SELECT column_name
FROM (DESCRIBE SELECT * FROM cloudflare.dns.records('some-zone'))
WHERE column_name = 'zone_id';

-- List active sessions for one account and one user (account_id, user_id
-- are required: each maps to the URL path).
SELECT name, expiration, metadata
FROM cloudflare.access.active_sessions
WHERE account_id = '<account_id>' AND user_id = '<user_id>';

-- List apps for one account (account_id is required: each maps to the URL
-- path).
SELECT id, name, type
FROM cloudflare.access.apps
WHERE account_id = '<account_id>';
```

## Documentation

- **[Orchard: vgi-cloudflare](https://query.farm/products/orchard/connectors/cloudflare/)**: every function and table, with examples you can run, and setup for each way to run the worker (release binary, signed Docker image, or your own server).
- [Catalog reference](https://query.farm/products/orchard/connectors/cloudflare/#catalog): the full list of functions and tables with their arguments and columns.
- [Executed notebooks](notebooks/README.md): worked analyses using the published worker.
- [What is VGI?](https://query.farm/vgi/): the protocol that connects workers like this one to DuckDB.

<p align="center">
  <a href="https://query.farm/vgi/"><img src="https://query.farm/media-kit/products/vgi/vgi-logo.png" alt="VGI: Vector Gateway Interface" width="160"></a>
</p>

## License

MIT, see [LICENSE](LICENSE). Written by [Query.Farm](https://query.farm).

Copyright 2026 Query Farm LLC - https://query.farm
