use ratatui_core::{buffer::Buffer, layout::Rect, style::Color};

#[test]
fn repro_frame_damage() {
    let mut before = Buffer::empty(Rect::new(10, 3, 7, 1));
    let mut after = Buffer::empty(before.area);
    before[(13, 3)].set_symbol("森");
    after[(12, 3)].set_symbol("湖").set_bg(Color::Yellow);

    // Clearing the old glyph can leave the replacement's colour at x=14.
    let mut tail = Color::Reset;
    for (x, y, cell) in before.diff_iter(&after) {
        if y == 3 && (x == 12 || x == 14) {
            tail = cell.bg;
        }
    }
    assert_eq!(tail, after[(14, 3)].bg);
}
