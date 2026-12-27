# Rune viewer icons

Only the 9 essential official Ladybug Tools artwork assets (`lbt/`) are embedded at compile time
via `include_bytes!` in `src/icons.rs`: the toolbar brand badge (`lbt/honeybee.png`), the North
compass (`lbt/compass.svg`), and the Honeybee Schema outliner/inspector/breadcrumb object icons
(`lbt/model.png`, `lbt/room.png`, `lbt/face.png`, `lbt/aperture.png`, `lbt/door.png`,
`lbt/shade.png`, `lbt/context_shade.png`). All standard UI controls use `rune-kit`'s native glyphs
and text-first components.

Render PNG assets as-is (downsampled with linear-light area filtering to 64×64). The SVG compass
watermark is rasterized to 48×48 and tinted via `El::pixels_tint`.

The official artwork repository asks users to request permission before use.
See its [copyright notice](https://github.com/ladybug-tools/artwork#copyright-notice).

| Relative path | Origin | Rendering |
| --- | --- | --- |
| `lbt/honeybee.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_bugs/png/honeybee.png) (600×600) | multicolor |
| `lbt/model.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/model.png) (450×450) | multicolor |
| `lbt/room.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/room.png) (450×450) | multicolor |
| `lbt/face.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/face.png) (450×450) | multicolor |
| `lbt/aperture.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/aperture.png) (450×450) | multicolor |
| `lbt/door.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/door.png) (450×450) | multicolor |
| `lbt/shade.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/shade.png) (450×450) | multicolor |
| `lbt/context_shade.png` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/honeybee/png/contextshade.png) (450×450) | multicolor |
| `lbt/compass.svg` | [Official](https://raw.githubusercontent.com/ladybug-tools/artwork/master/icons_components/ladybug/svg/compass.svg) | tinted-svg |
