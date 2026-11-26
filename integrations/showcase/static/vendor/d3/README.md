# d3 (third-party, ISC)

`d3-7.9.2.min.js` is `dist/d3.min.js` from the npm package `d3@7.9.2`,
unmodified. Its license and copyright notice are in `LICENSE`.

The graph explorer (`/graph` and the Graph section of `/`) loads it from
`/static`, so no page fetches a script from another site.

- Source: the npm package tarball `d3-7.9.2.tgz`
- npm integrity of that tarball (`npm view d3@7.9.2 dist.integrity`):
  `sha512-ZKb/mONPVKzaO5UlcWcwN8bS4ezvQaYu+bsou+XgNABdGC800kwH651ADTbbTxMPHW13UlvbQafdmJQDk1w7Mg==`
- sha256 of `d3-7.9.2.min.js`:
  `912111098ea99503a6f4967361d2bbdc9dbf58cf9c678c8e27e5b02d1a07f0c1`
  (`test/test_showcase_unit.py` checks it)

To update: download the new tarball, check its sha512 against
`npm view d3@<version> dist.integrity`, copy `package/dist/d3.min.js` to
`d3-<version>.min.js` and `package/LICENSE` here, then update the two
`<script>` tags, this file and the test.
