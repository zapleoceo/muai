// Apply only an explicit light choice before the shell and login pages render.
try {
  if (localStorage.getItem("vera-os.dark") === "false") {
    document.body.classList.remove("dark");
    document.querySelector('meta[name="theme-color"]').content = "#e4e8f0";
  }
} catch { /* Private storage may be disabled. Keep the default dark theme. */ }
