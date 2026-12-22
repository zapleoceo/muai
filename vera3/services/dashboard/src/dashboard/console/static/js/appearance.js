// Apply only an explicit light choice before the shell and login pages render.
try {
  if (localStorage.getItem("vera-os.dark") === "false") document.body.classList.remove("dark");
} catch { /* Private storage may be disabled. Keep the default dark theme. */ }

/** The browser chrome takes its colour from the token, for the page and for the theme switch in the bar. */
window.paintThemeColor = () => {
  const color = getComputedStyle(document.body).getPropertyValue("--desktop").trim();
  if (color) document.querySelector('meta[name="theme-color"]')?.setAttribute("content", color);
};
window.paintThemeColor();
