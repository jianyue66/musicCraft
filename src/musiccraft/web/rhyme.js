const rhymeTones = ["", "阴平", "阳平", "上声", "去声"];
const rhymeNames = new Map();
let rhymeQuery = 0;

async function showRhymeResults(load, render) {
  const query = ++rhymeQuery;
  const status = byId("rhyme-status");
  status.textContent = "查询中…";
  byId("rhyme-results").replaceChildren();
  try {
    const data = await load();
    if (query === rhymeQuery) status.textContent = render(data) ?? "";
  } catch (error) {
    if (query === rhymeQuery) status.textContent = error.message;
  }
}

function rhymeResult(text) {
  const row = document.createElement("p");
  row.textContent = text;
  byId("rhyme-results").append(row);
}

byId("rhyme-settings").onclick = async () => {
  if (!toggleUtilityTab("rhyme")) return;
  try {
    const { departments, source } = await request("/api/rhyme/departments");
    const select = byId("rhyme-department");
    const selected = select.value;
    select.replaceChildren(new Option("选择韵部", ""));
    for (const department of departments) {
      rhymeNames.set(department.id, department.name);
      select.add(new Option(`${department.name} · ${department.finals.join("、")}`, department.id));
    }
    select.value = selected;
    const link = document.createElement("a");
    link.href = source.url;
    link.textContent = source.title;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    byId("rhyme-source").replaceChildren("来源：", link, ` · ${source.retrieved_at.slice(0, 10)}`);
    if (!rhymeQuery) byId("rhyme-status").textContent = "";
  } catch (error) {
    byId("rhyme-status").textContent = error.message;
  }
};

byId("rhyme-search").onsubmit = (event) => {
  event.preventDefault();
  const char = byId("rhyme-character").value.trim();
  const query = new URLSearchParams({ char });
  showRhymeResults(() => request(`/api/rhyme/character?${query}`), ({ entries }) => {
    for (const entry of entries) {
      const details = [...entry.sections, ...entry.notes].join("、");
      rhymeResult(`${entry.char} · ${entry.rhyme_name} · ${entry.pingze}（${details}）`);
    }
    if (!entries.length) return `韵书未收录「${char}」。`;
  });
};

byId("rhyme-department").onchange = (event) => {
  const id = event.target.value;
  if (!id) return;
  showRhymeResults(() => request(`/api/rhyme/department/${id}`), ({ department, entries }) => {
    for (let tone = 1; tone <= 4; tone++) {
      const chars = entries.filter((entry) => entry.tone === tone).map((entry) => entry.char).join("");
      rhymeResult(`${rhymeTones[tone]}：${chars}`);
    }
    return `${department.name} · ${department.finals.join("、")}`;
  });
};

byId("rhyme-check").onsubmit = (event) => {
  event.preventDefault();
  const text = byId("rhyme-lyrics").value;
  const names = (ids) => ids.map((id) => rhymeNames.get(id) ?? id).join("、");
  showRhymeResults(() => post("/api/rhyme/check", { text }), ({ endings, common_rhyme_ids: shared }) => {
    for (const item of endings) rhymeResult(`${item.line} → ${item.char}：${names(item.rhyme_ids) || "未收录"}`);
    if (endings.length < 2) return "请至少输入两句歌词。";
    if (endings.some((item) => !item.rhyme_ids.length)) return "有韵脚未收录，无法核对全部句子。";
    return shared.length ? `可能同韵：${names(shared)}。多音字请结合语境核对。` : "未找到共同韵部。";
  });
};
