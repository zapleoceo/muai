"""Удерживает блок стола на экране, пока соседи над ним дорисовываются."""
from __future__ import annotations


async def hold_in_view(block) -> None:
    """Блок читает данные только на экране. Сцена над ним растёт от данных и уносит его: тогда прокрутить снова."""
    await block.evaluate("""el => {
      window.heldInView?.disconnect();
      const show = () => {
        const box = el.getBoundingClientRect();
        if (box.bottom <= 0 || box.top >= innerHeight) el.scrollIntoView({block: 'center'});
      };
      window.heldInView = new ResizeObserver(show);
      for (let node = el.parentElement; node; node = node.parentElement) {
        for (const child of node.children) window.heldInView.observe(child);
      }
      show();
    }""")
    await block.scroll_into_view_if_needed()
