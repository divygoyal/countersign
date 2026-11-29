// Pull chatCard out of the dashboard page and run it on alerts given as JSON on stdin: [[subject, body], ...].
// Used by tests/test_chatcard.py to hold the phone preview to the same layout as chatcard.py.
import fs from "node:fs";

const page = fs.readFileSync(process.argv[2], "utf8");
const src = page.slice(page.lastIndexOf("<script>") + 8, page.lastIndexOf("</script>"));
const at = name => { const i = src.indexOf(name); if (i < 0) throw new Error("not found in the page: " + name); return i; };
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const cap1 = s => (s ? s[0].toUpperCase() + s.slice(1) : s);
const names = src.slice(at("const CHECK_NAMES = "), src.indexOf("};", at("const CHECK_NAMES = ")) + 2);
const card = src.slice(at("const CARD_ICONS = "), at("/* ============ connections: what is plugged in"));
const chatCard = new Function("esc", "cap1", names + "\n" + card + "\nreturn chatCard;")(esc, cap1);
const alerts = JSON.parse(fs.readFileSync(0, "utf8"));
process.stdout.write(JSON.stringify(alerts.map(([subject, body]) => chatCard(subject, body))));
