// Pull the chain check out of the dashboard page (the "Verify the chain" and "Tamper with one line" buttons) and run it on
// trace files, as the browser runs it: SHA-256 from WebCrypto, which Node has too. Used by tests/test_page_verify.py to hold
// the page to `countersign verify` (trace.py).
// stdin:  {"verify": [trace, ...], "tamper": [[trace, where_to_write_the_changed_copy], ...]}
// stdout: {"verify": [result, ...], "tamper": [{line, kind, field, before, after, ..., result}, ...]}
import fs from "node:fs";

const page = fs.readFileSync(process.argv[2], "utf8");
const src = page.slice(page.lastIndexOf("<script>") + 8, page.lastIndexOf("</script>"));
const at = name => { const i = src.indexOf(name); if (i < 0) throw new Error("not found in the page: " + name); return i; };
const CHAIN = new Function(src.slice(at("const CHAIN = "), at("/* ============ the chain check, on screen")) + "\nreturn CHAIN;")();
const job = JSON.parse(fs.readFileSync(0, "utf8"));
const read = p => fs.readFileSync(p, "utf8");
const out = {verify: [], tamper: []};
for (const p of job.verify || []) out.verify.push(await CHAIN.verify(read(p)));
for (const [p, copy] of job.tamper || []) {
  const {text, ...t} = CHAIN.tamper(read(p));
  fs.writeFileSync(copy, text, "utf8");
  out.tamper.push({...t, result: await CHAIN.verify(text)});
}
process.stdout.write(JSON.stringify(out));
