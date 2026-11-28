# CircleChat UI

Source: local checkout `D:/projects/multi-agent`, upstream <https://github.com/tashfeenahmed/circlechat>.

The workbench frontend uses CircleChat's stylesheet (`web/src/styles.css`), SVG icon symbols (`web/src/ui/Sprite.tsx`), and four avatar assets (`web/public/avatars/set/`). These files are distributed under AGPL-3.0-only. The original license is included as `CircleChat-LICENSE.txt`.

`app/static/style.css`, `app/static/index.html`, and `app/static/app.js` adapt that UI to this project's Python API and retain AGPL-3.0-only notices. The local workspace contains the corresponding frontend source.

The application is an independent multi-agent workbench; it is not an official CircleChat distribution.

# Markdown and mathematics

The frontend locally bundles markdown-it 15.0.3 (<https://github.com/markdown-it/markdown-it>, MIT) and KaTeX 0.19.1 (<https://github.com/KaTeX/KaTeX>, MIT). License texts are included as `markdown-it-LICENSE.txt` and `katex-LICENSE.txt`. Minified browser distributions and KaTeX WOFF2 fonts are in `app/static/vendor/`; each package has a `VERSION.json` recording its source and verified npm integrity hash. No runtime CDN requests are used.
