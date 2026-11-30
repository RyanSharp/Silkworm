# three.js, vendored

The Playground's 3D model viewer (`assets/model/`) runs inside a sandboxed
frame whose CSP loads scripts only from the model's own directory, so three.js
is served from here rather than a CDN.

- Version: three@0.147.0 (npm), the last release with the classic
  (non-module) `examples/js` builds -- a sandboxed frame cannot load ES
  modules from this server without CORS headers.
- Files: `build/three.min.js`, `examples/js/loaders/STLLoader.js`,
  `examples/js/controls/OrbitControls.js`, unmodified, and `LICENSE` (MIT).
- Tarball sha1 1974af9e8e0c1efb3a8561334d57c0b6c29a7951, matching the npm
  registry's `dist.shasum`.
