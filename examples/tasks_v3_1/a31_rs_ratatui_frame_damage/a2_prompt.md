# Dashboard redraw leaves a colored stripe or missing marker

When a label moves left across a double-width character, the next frame sometimes
has a stray colored or decorated space beside it. Other times a marker that
should be there disappears. This also occurs when the first label shrinks and
the text immediately following it changes.

Fix incremental drawing so applying the reported updates produces the intended
text and styling, even if the previous frame stores stale content under a wide
glyph. Damage stops at the row boundary. Keep updates minimal: do not repaint
unaffected cells or redraw the whole line. Respect existing skip, forced-width
and always-update behavior, including in offset viewports.
