# Bundled icons

The SVG files in this folder are copied unmodified from **Lucide** (https://lucide.dev), release **1.73.0**
(2026-11-14), https://github.com/lucide-icons/lucide/tree/1.73.0/icons , and are used under the licence in
`LICENSE.txt` (ISC, with the MIT notice for the icons derived from Feather).

They are recoloured at run time from the design tokens (the `currentColor` of each file is replaced), so no
colour is stored in the files. Add an icon by copying its file from the same release and recording it in
`../icons.py` (`INVENTORY`). The licence file must stay with the icons, and `THIRD_PARTY_NOTICES.md` at the
repository root names this dependency.

`layout-dashboard.svg` was added for the Dashboard page. It is written out from Lucide's `layout-dashboard` icon (four rounded
rectangles) rather than copied byte for byte from the 1.73.0 release folder; compare it with that file when the icons are next updated.

`settings.svg` (the gear for the Settings page) is likewise written out from Lucide's `settings` icon rather than copied byte for byte from the 1.73.0 release folder; compare it with that file when the icons are next updated.

`activity.svg` (the Activity page) is likewise written out from Lucide's `activity` icon rather than copied byte for byte from the 1.73.0 release folder; compare it with that file when the icons are next updated.

`archive.svg` (the Backup page) is likewise written out from Lucide's `archive` icon rather than copied byte for byte from the 1.73.0 release folder; compare it with that file when the icons are next updated.
