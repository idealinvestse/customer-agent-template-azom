// Offsets in the API count Unicode code points. A DOM Range uses UTF-16.
(() => {
  "use strict";
  function showExcerpt(source, start, end) {
    const text = Array.from(source.textContent);
    if (start < 0 || start >= end || end > text.length) return;
    start = text.slice(0, start).join("").length;
    end = text.slice(0, end).join("").length;
    const walker = document.createTreeWalker(source, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    let node;
    let offset = 0;
    while ((node = walker.nextNode())) {
      const next = offset + node.length;
      if (offset <= start && start < next) range.setStart(node, start - offset);
      if (end <= next) {
        range.setEnd(node, end - offset);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        source.scrollIntoView({block: "center"});
        return;
      }
      offset = next;
    }
  }

  document.querySelectorAll("[data-proposal]").forEach((section) => {
    const fields = Array.from(section.querySelectorAll("[data-field]"));
    section.querySelectorAll("[data-show-excerpt]").forEach((button) => {
      const source = fields.find((field) => field.dataset.field === button.dataset.showExcerpt);
      if (!source) return;
      button.hidden = false;
      button.addEventListener("click", () => {
        showExcerpt(source, Number(button.dataset.start), Number(button.dataset.end));
      });
    });

    const form = section.querySelector("[data-comment-form]");
    if (!form) return;
    const quote = form.querySelector("[data-quote]");
    function clear() {
      form.elements.start.value = "";
      form.elements.end.value = "";
      quote.querySelector("blockquote").textContent = "";
      quote.hidden = true;
    }
    form.elements.field.addEventListener("change", clear);
    form.querySelector("[data-clear]").addEventListener("click", clear);

    function capture() {
      const selection = window.getSelection();
      if (!selection || selection.rangeCount !== 1 || selection.isCollapsed) return;
      const range = selection.getRangeAt(0);
      const source = fields.find((field) => field.contains(range.commonAncestorContainer));
      const excerpt = range.toString();
      if (!source || !excerpt.trim()) return;
      const prefix = range.cloneRange();
      prefix.selectNodeContents(source);
      prefix.setEnd(range.startContainer, range.startOffset);
      const start = Array.from(prefix.toString()).length;
      const end = start + Array.from(excerpt).length;
      if (Array.from(source.textContent).slice(start, end).join("") !== excerpt) return;
      form.elements.field.value = source.dataset.field;
      form.elements.start.value = String(start);
      form.elements.end.value = String(end);
      quote.querySelector("blockquote").textContent = excerpt;
      quote.hidden = false;
      form.closest("[data-composer]").open = true;
    }
    fields.forEach((source) => {
      source.addEventListener("pointerup", capture);
      source.addEventListener("keyup", capture);
      source.addEventListener("touchend", () => window.requestAnimationFrame(capture));
    });
  });
})();
