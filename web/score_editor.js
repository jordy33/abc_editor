/*
 * Standalone shell around the YuE2 piano roll.
 *
 * This is `web/score_editor.js` from the ComfyUI custom node with the ComfyUI
 * integration removed. What changed:
 *
 *   import { app } from "../../scripts/app.js"   -> deleted
 *   import { api } from "../../scripts/api.js"   -> deleted
 *   api.fetchApi(path, {...})                    -> fetch(path, {...})
 *   node/widget source of truth                  -> a plain in-memory string
 *   node.size / setDirtyCanvas                   -> real DOM layout
 *   "Expand" moved the DOM into document.body    -> a CSS class toggle
 *   Import/Export used a hidden <input type=file> -> kept, plus native save
 *
 * The piano roll itself (`./piano_roll.js`) is byte-identical to the ComfyUI
 * version. Everything it touches is routed through the ScoreEditor shape it
 * already expected: `.data`, `.commit()`, `.busy`, `.root`, `.piano`.
 */

import { PianoRoll, el, button } from "./piano_roll.js";
import { NotationView } from "./notation_view.js";

const STORAGE_KEY = "fl-yue2-abc-editor/score";

// Mirror app/musicxml.py's limit so the browser can fail fast and clearly.
const MUSICXML_MAX_FILE = 16 * 1024 * 1024;

function base64ToBytes(text) {
    const binary = atob(text);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return bytes;
}

async function fileToBase64(file) {
    const bytes = new Uint8Array(await file.arrayBuffer());
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
        binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
}

class ScoreEditor {
    constructor() {
        this.revision = 0;
        this.undo = [];
        this.redo = [];
        this.root = el("div");
        this.root.className = "fl-yue2-editor";
        this.root.tabIndex = 0;
        this.content = el("div", null, this.root);
        this.content.className = "fl-yue2-content";

        // The piano roll reads `this.editor.root.focus(...)` for keyboard input.
        this.root.addEventListener("keydown", event => this.onKeyDown(event));

        const toolbar = el("div", null, this.content);
        toolbar.className = "row";
        this.pianoButton = button(toolbar, "Piano roll", () => this.showPiano());
        this.notationButton = button(toolbar, "Partitura", () => this.showPane("notation"));
        button(toolbar, "New blank score", () => this.commit(data => {
            data.roll.tracks = { Vocal: [], Ins: [] };
            data.roll.chords = [];
            data.roll.sections = [{ name: "verse", bars: 4 }];
        }), true);
        button(toolbar, "Advanced ABC", () => this.showPane("raw"), true);
        button(toolbar, "Import ABC", () => this.file.click(), true);
        button(toolbar, "Export ABC", () => this.export(), true);
        this.xmlExportButton = button(toolbar, "Export MusicXML", () => this.exportMusicXml(), true);
        this.xmlImportButton = button(toolbar, "Import MusicXML", () => this.xmlFile.click(), true);
        this.helpButton = button(toolbar, "MuseScore help", () => this.toggleHelp(), true);
        this.undoButton = button(toolbar, "Undo", () => this.restore(false), true);
        this.redoButton = button(toolbar, "Redo", () => this.restore(true), true);
        button(toolbar, "Expand / close", () => this.expand(!this.expanded), true);

        this.file = el("input", null, this.content);
        this.file.type = "file";
        this.file.accept = ".abc,.txt";
        this.file.hidden = true;
        this.file.onchange = async () => {
            const file = this.file.files[0];
            if (!file) return;
            if (file.size > 200000) { this.file.value = ""; return this.status("Maximum score file size is 200 KB.", true); }
            const text = await file.text();
            this.file.value = "";
            this.pushUndo();
            this.write(text);
            if (await this.validate()) {
                this.showPane(this.data.grid_available ? "piano" : "notation");
            }
        };

        this.xmlFile = el("input", null, this.content);
        this.xmlFile.type = "file";
        this.xmlFile.accept = ".musicxml,.xml,application/vnd.recordare.musicxml+xml,application/xml,text/xml";
        this.xmlFile.hidden = true;
        this.xmlFile.onchange = async () => {
            const file = this.xmlFile.files[0];
            this.xmlFile.value = "";
            if (file) await this.importMusicXml(file);
        };

        this.message = el("div", "Loading score…", this.content);
        this.message.className = "status";
        this.pane = "piano";
        this.piano = el("div", null, this.content);
        this.piano.className = "piano-pane";
        this.roll = new PianoRoll(this);
        this.notation = el("div", null, this.content);
        this.notation.hidden = true;
        this.notationView = new NotationView(this, this.notation);
        this.raw = el("textarea", null, this.content);
        this.raw.hidden = true;
        this.raw.spellcheck = false;
        this.raw.setAttribute("aria-label", "Advanced ABC source");
        this.raw.oninput = () => {
            this.revision++;
            this.roll.pause();
            this.pianoButton.disabled = true;
            this.write(this.raw.value);
            clearTimeout(this.timer);
            this.timer = setTimeout(() => this.validate(), 450);
        };
        el("p", "Piano-roll preview plays a simple melody sound; the Partitura view plays a General MIDI piano. This editor only reads and writes ABC notation — it does not generate the final audio.", this.content).className = "help";
        this.helpPanel = this.buildMuseScoreHelp();

        this.observer = new ResizeObserver(() => this.scheduleLayout());
        this.observer.observe(this.content);
        this.load();
    }

    /* ---------------------------------------------------------------- layout */

    scheduleLayout() {
        cancelAnimationFrame(this.layoutFrame);
        this.layoutFrame = requestAnimationFrame(() => {
            const width = this.content.clientWidth;
            if (!width || width === this.contentWidth) return;
            this.contentWidth = width;
            if (this.roll.scroll && this.data?.grid_available) this.roll.draw();
        });
    }

    expand(expanded) {
        if (expanded === !!this.expanded) return;
        this.expanded = expanded;
        this.root.classList.toggle("fl-yue2-expanded", expanded);
        document.body.classList.toggle("expanded-open", expanded);
        this.root.focus();
        this.scheduleLayout();
    }

    destroy() {
        this.expand(false);
        this.observer.disconnect();
        cancelAnimationFrame(this.layoutFrame);
        this.revision++;
        clearTimeout(this.timer);
        this.roll.stop();
        this.notationView.stop();
    }

    /* -------------------------------------------------------------- keyboard */

    onKeyDown(event) {
        if (["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName)) return;
        if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "z") {
            event.preventDefault();
            this.restore(event.shiftKey);
            return;
        }
        if (this.pane === "notation") {
            if (this.notationView.onKey(event)) { event.preventDefault(); return; }
            if (event.key === "Escape") this.expand(false);
            return;
        }
        if (event.key === "Delete" || event.key === "Backspace") { event.preventDefault(); this.roll.deleteNote(); }
        if (event.code === "Space") { event.preventDefault(); if (!event.repeat) this.roll.togglePlayback(); }
        if (event.key === "Escape") this.expand(false);
        if (["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"].includes(event.key)) {
            event.preventDefault();
            this.roll.nudge(event.key, event.shiftKey);
        }
    }

    /* ----------------------------------------------------------------- state */

    status(text, error = false) {
        this.message.textContent = text;
        this.message.className = "status" + (error ? " error" : "");
    }

    write(text) {
        this.source = text;
        this.raw.value = text;
        try { localStorage.setItem(STORAGE_KEY, text); } catch { /* private mode */ }
    }

    pushUndo() {
        const value = typeof this.source === "string" ? this.source : this.raw.value;
        if (this.undo[this.undo.length - 1] === value) return;
        this.undo.push(value);
        if (this.undo.length > 50) this.undo.shift();
        this.redo = [];
    }

    async load() {
        this.roll.stop();
        this.undo = [];
        this.redo = [];
        let saved = null;
        try { saved = localStorage.getItem(STORAGE_KEY); } catch { /* private mode */ }
        if (saved) {
            this.source = saved;
        } else {
            // ComfyUI's widget always carried a starting score; fetch the same
            // default from the server so a fresh browser opens a valid score.
            try {
                const response = await fetch("/fl_yue2/score/default");
                this.source = (await response.json()).score_abc;
            } catch {
                this.source = "";
            }
        }
        this.raw.value = this.source;
        this.validate();
    }

    /* --------------------------------------------------------------- network */

    async request(path, body) {
        const response = await fetch(path, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
        });
        let result;
        try {
            result = await response.json();
        } catch {
            throw new Error(`The editor server did not return JSON (HTTP ${response.status}). Is server.py still running?`);
        }
        if (!response.ok) throw new Error(result.error || "Score validation failed.");
        return result;
    }

    async validate() {
        clearTimeout(this.timer);
        this.roll.pause();
        const revision = ++this.revision;
        try {
            const result = await this.request("/fl_yue2/score/validate", { score_abc: this.source });
            if (revision !== this.revision) return false;
            this.accept(result);
            return true;
        } catch (error) {
            if (revision === this.revision) {
                this.status(error.message, true);
                this.pianoButton.disabled = true;
                this.xmlExportButton.disabled = true;
                this.xmlImportButton.disabled = true;
                this.notationButton.disabled = true;
                this.pane = "raw";
                this.piano.hidden = true;
                this.notation.hidden = true;
                this.raw.hidden = false;
            }
            return false;
        }
    }

    accept(result) {
        this.data = result;
        this.write(result.abc);
        this.pianoButton.disabled = !result.grid_available;
        this.xmlExportButton.disabled = false;
        this.xmlImportButton.disabled = false;
        this.notationButton.disabled = false;
        this.status(`${result.bars} bars · ${result.bpm} BPM · about ${Math.round(result.seconds)} seconds`);
        this.undoButton.disabled = !this.undo.length;
        this.redoButton.disabled = !this.redo.length;
        if (!result.grid_available && this.pane === "piano") {
            // The grid cannot show meter/key changes; the notation view can.
            this.pane = "notation";
            this.status(`${result.bars} bars · ${result.bpm} BPM · about ${Math.round(result.seconds)} seconds — meter/key changes: shown in Partitura.`);
        }
        this.piano.hidden = this.pane !== "piano";
        this.notation.hidden = this.pane !== "notation";
        this.raw.hidden = this.pane !== "raw";
        if (result.grid_available) this.roll.render();
        if (this.pane === "notation") this.notationView.render();
    }

    /* What a MusicXML file must contain to come back in as a score. Written out
       in the editor because the round trip fails late and cryptically otherwise:
       a missing staff or a resequenced rehearsal mark only shows up on import.
       Shortcuts verified against handbook.musescore.org (text/chord-symbols,
       text/rehearsal-marks). */
    buildMuseScoreHelp() {
        const panel = el("div", null, this.content);
        panel.className = "help-panel";
        panel.hidden = true;

        const section = (title) => {
            el("h3", title, panel);
            const list = el("ul", null, panel);
            return (text) => el("li", text, list);
        };

        el("h2", "What this editor needs from MuseScore", panel);
        el("p", "A score is two monophonic staves plus chord symbols. Keep these and the "
            + "round trip works; break one and the import stops and says which.", panel);

        let add = section("The two staves");
        add("The score must have exactly two staves, in this order: Vocal first, Ins second. "
            + "Export MusicXML names them for you — keep those names.");
        add("One note at a time on each staff. No chords (stacked noteheads), no second voice, "
            + "no divisi. Both YuE2 voices are monophonic, so polyphony is rejected rather than "
            + "silently flattened.");
        add("One staff per part. Do not add a grand staff, a piano reduction, or extra instruments.");
        add("Concert pitch. A transposing instrument is rejected — write it as it sounds.");

        add = section("Chord symbols (the harmony)");
        add("Put them on the Vocal staff. Chords on Ins are ignored on import.");
        add("To enter one: click the note or rest where it goes, press ⌘K (Ctrl+K on Windows), "
            + "type the chord, then ⌘→ (Ctrl+→) to jump to the next measure. Esc finishes.");
        add("Space moves to the next note or beat, not the next bar — use ⌘→ for one chord per bar.");
        add("Spelling that survives the trip: root A–G with #, b, ## or bb; then nothing for major, "
            + "or m, dim, aug, 7, maj7, m7, dim7, m7b5, sus4, sus2, 6, m6, 7sus4, m(maj7). "
            + "Slash bass like C#m/G# works too.");
        add("Anything richer — add9, 9, 11, 13, alterations, N.C., Roman numerals or Nashville "
            + "numbers — cannot be written in this ABC dialect. It is skipped with a warning and "
            + "the bar keeps no chord, so avoid it.");
        add("Chords replace the ABC's own. A file with no chord symbols at all leaves them alone.");

        add = section("Section labels (intro, verse, chorus…)");
        add("Sections travel as rehearsal marks. Click the first note or rest of the section, "
            + "press ⌘M (Ctrl+M on Windows), and type the name: intro, verse, pre-chorus, chorus, "
            + "bridge, interlude, outro.");
        add("Do not use Tools → Resequence Rehearsal Marks. It renames every mark to A, B, C and "
            + "destroys the section names.");
        add("Marks dropped from the Text palette are auto-named A, B, C — type the real name instead.");
        add("Section names are only read when the file rebuilds a whole score. When the file matches "
            + "a loaded ABC, that ABC's sections win.");

        add = section("Structure that must not change");
        add("The same number of measures. Adding or removing one makes the file belong to a "
            + "different song: the import then rebuilds the score from the file instead of "
            + "merging into the loaded one.");
        add("No pickup (anacrusis) measure, and no measure numbered 0.");
        add("One meter and one key for the whole song, unless the ABC already changes meter per bar.");
        add("No tuplets, grace notes, or cue notes. Straight rhythms only — anything off the "
            + "1/256-quarter grid is rejected rather than rounded.");
        add("Ties, not slurs, for a note held across a barline. An unclosed tie is rejected.");

        add = section("Saving the file");
        add("File → Export → Uncompressed MusicXML (.musicxml or .xml). Compressed .mxl is rejected.");
        add("Lyrics, dynamics, articulations, slurs and instrument choices are ignored — only "
            + "notes and chord symbols are read.");

        el("p", "Tempo and key signature in the file are reported but not applied when a score is "
            + "already loaded; the ABC keeps its own. They are used when the file builds a new score.",
            panel).className = "help";
        return panel;
    }

    toggleHelp() {
        this.helpPanel.hidden = !this.helpPanel.hidden;
        if (!this.helpPanel.hidden) this.helpPanel.scrollIntoView({ block: "nearest" });
    }

    showPane(name) {
        if (name === "piano" && (!this.data || this.pianoButton.disabled)) return;
        if (name === "notation" && (!this.data || this.notationButton.disabled)) return;
        this.roll.pause();
        this.notationView.stop();
        this.pane = name;
        this.piano.hidden = name !== "piano";
        this.notation.hidden = name !== "notation";
        this.raw.hidden = name !== "raw";
        if (name === "notation") this.notationView.render();
    }

    showPiano() {
        this.showPane("piano");
    }

    async commit(change) {
        if (this.busy) return;
        this.roll.pause();
        this.busy = true;
        const before = this.source;
        const draft = structuredClone(this.data);
        const revision = ++this.revision;
        try {
            change(draft);
            const result = await this.request("/fl_yue2/score/build", draft);
            if (revision !== this.revision) return;
            if (this.undo[this.undo.length - 1] !== before) this.undo.push(before);
            if (this.undo.length > 50) this.undo.shift();
            this.redo = [];
            this.accept(result);
            return true;
        } catch (error) {
            if (revision === this.revision) {
                this.roll.render();
                this.status(error.message, true);
            }
            return false;
        } finally {
            this.busy = false;
        }
    }

    async restore(redo) {
        const from = redo ? this.redo : this.undo;
        const to = redo ? this.undo : this.redo;
        if (!from.length || this.busy) return;
        this.roll.stop();
        to.push(this.source);
        this.write(from.pop());
        await this.validate();
    }

    async export() {
        if (!await this.validate()) return;
        // Prefer the native save panel, fall back to a download link.
        const name = "yue2-score.abc";
        if (window.showSaveFilePicker) {
            try {
                const handle = await window.showSaveFilePicker({
                    suggestedName: name,
                    types: [{ description: "ABC notation", accept: { "text/plain": [".abc"] } }],
                });
                const writable = await handle.createWritable();
                await writable.write(this.data.abc);
                await writable.close();
                this.status(`Saved ${handle.name}`);
                return;
            } catch (error) {
                if (error.name === "AbortError") return; // user cancelled
            }
        }
        const url = URL.createObjectURL(new Blob([this.data.abc], { type: "text/plain" }));
        const link = el("a");
        link.href = url;
        link.download = name;
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    async exportMusicXml() {
        if (!await this.validate()) return;
        try {
            const result = await this.request("/fl_yue2/score/musicxml/export", {
                score_abc: this.data.abc,
                name: "yue2-score",
            });
            const file = (result.files || [])[0];
            if (!file) throw new Error("The score produced no MusicXML file.");
            const bytes = base64ToBytes(file.data);
            const suggested = /\.musicxml$/i.test(file.name) ? file.name : `${file.name}.musicxml`;
            const done = `Exported ${this.describeMusicXmlExport(result.summary)}`;
            if (window.showSaveFilePicker) {
                try {
                    const handle = await window.showSaveFilePicker({
                        suggestedName: suggested,
                        types: [{
                            description: "MusicXML score",
                            accept: { "application/vnd.recordare.musicxml+xml": [".musicxml", ".xml"] },
                        }],
                    });
                    const writable = await handle.createWritable();
                    await writable.write(bytes);
                    await writable.close();
                    this.status(`${done} to ${handle.name}.`);
                    return;
                } catch (error) {
                    if (error.name === "AbortError") return; // user cancelled
                }
            }
            const url = URL.createObjectURL(new Blob([bytes], { type: "application/vnd.recordare.musicxml+xml" }));
            const link = el("a");
            link.href = url;
            link.download = suggested;
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1500);
            this.status(`${done}.`);
        } catch (error) {
            this.status(error.message, true);
        }
    }

    async importMusicXml(file) {
        if (!file) return;
        if (!/\.(musicxml|xml)$/i.test(file.name)) {
            this.status(`"${file.name}" is not a .musicxml or .xml file.`, true);
            return;
        }
        if (file.size > MUSICXML_MAX_FILE) {
            this.status(`"${file.name}" is larger than 16 MB.`, true);
            return;
        }
        let encoded;
        try {
            encoded = await fileToBase64(file);
        } catch (error) {
            this.status(`Could not read ${file.name}: ${error.message}`, true);
            return;
        }
        if (!await this.validate()) return;
        try {
            const result = await this.request("/fl_yue2/score/musicxml/import", {
                score_abc: this.data.abc,
                name: file.name,
                data: encoded,
            });
            this.pushUndo();
            this.accept(result);
            this.status(this.describeMusicXmlImport(result.import));
        } catch (error) {
            this.status(error.message, true);
        }
    }

    describeMusicXmlExport(summary = {}) {
        const notes = summary.notes || {};
        return `${summary.bars || 0} bars and 2 parts `
            + `(Vocal ${notes.Vocal || 0} notes, Ins ${notes.Ins || 0} notes)`;
    }

    describeMusicXmlImport(summary = {}) {
        const notes = summary.notes || {};
        const warnings = summary.warnings || [];
        const name = summary.file || "the MusicXML file";
        const changed = summary.chords_changed || [];
        const detail = `${summary.bars || 0} bars; Vocal ${notes.Vocal || 0} notes, Ins ${notes.Ins || 0} notes`;
        let text;
        if (summary.standalone) {
            // Say that the whole score was replaced, not just its notes: the file
            // did not match what was loaded, so this is a bigger change than the
            // button's name suggests, and Undo is the way back.
            const made = summary.created || {};
            text = `${name} did not match the loaded score, so a new score was built from it `
                + `(${detail}): ${made.meter || "?"}, ${made.key || "?"}, ${made.bpm || "?"} BPM, `
                + `${(made.sections || []).length} section(s). Undo restores the previous score.`;
        } else if (summary.unchanged) {
            text = `Re-imported ${name} with no note or chord changes (${detail}).`;
        } else {
            text = `Imported ${name} (${detail}). The ABC keeps its tempo, key, and sections.`;
        }
        if (changed.length) {
            // Name the first few so a mistyped chord is obvious without diffing.
            const shown = changed.slice(0, 3)
                .map(item => `bar ${item.measure} ${item.from || "-"}→${item.to || "-"}`)
                .join(", ");
            text += ` ${changed.length} chord${changed.length === 1 ? "" : "s"} changed: ${shown}`
                + (changed.length > 3 ? `, +${changed.length - 3} more.` : ".");
        }
        if (warnings.length) {
            text += " " + warnings.slice(0, 2).join(" ");
            if (warnings.length > 2) text += ` (+${warnings.length - 2} more; see the browser console)`;
            console.info("MusicXML import warnings:", warnings);
        }
        return text;
    }
}

const editor = new ScoreEditor();
document.getElementById("editor").append(editor.root);
window.yue2Editor = editor;
