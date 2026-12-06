// Column filters and keyboard sorting for tables rendered by snippets/table.html.
// Sorting itself is done by sortable-tablesort (click on a column header).
//
// Each filterable column header gets a funnel icon that opens a dropdown with a
// filter matching the column's content: a from/to date range for dates (cells
// with data-date), a min/max range for numbers (data-sort or the cell text) and
// a text filter otherwise. The icon is filled while the column is filtered.
document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("table.sortable").forEach((table) => {
        addColumnFilters(table);
        makeHeadersKeyboardSortable(table);
    });
});

function cellValue(cell) {
    return cell.dataset.sort ?? cell.textContent.trim();
}

function columnType(table, index) {
    let type = null;
    for (const row of table.tBodies[0].rows) {
        const cell = row.cells[index];
        if (!cell || cellValue(cell) === "") continue;
        // e.g. "Mark as completed" actions: nothing to filter
        if (cell.querySelector("button, input, select")) return null;
        let cellType = "text";
        if (cell.dataset.date !== undefined) cellType = "date";
        else if (!isNaN(Number(cellValue(cell)))) cellType = "number";
        if (type !== null && type !== cellType) return "text";
        type = cellType;
    }
    return type;
}

function filterInput(type, column, operation, placeholder, label) {
    const input = document.createElement("input");
    input.type = type;
    input.className = "form-control form-control-sm";
    input.dataset.column = column;
    input.dataset.operation = operation;
    input.setAttribute("aria-label", label);
    if (placeholder) input.placeholder = placeholder;
    if (type === "number") input.step = "any";
    return input;
}

function filterMenu(table, header, column, type) {
    const labels = table.dataset;
    const name = header.textContent.trim();

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "btn btn-link btn-sm p-0 ms-1 align-baseline text-reset table-filter-toggle";
    toggle.setAttribute("aria-label", `${name}: ${labels.labelFilter}`);
    toggle.title = labels.labelFilter;
    // Bootstrap opens the menu (with the instance and options created below)
    // and closes it on outside clicks
    toggle.dataset.bsToggle = "dropdown";
    toggle.innerHTML = '<i class="bi bi-funnel"></i>';

    const menu = document.createElement("div");
    menu.className = "dropdown-menu p-2 fw-normal";
    menu.style.minWidth = type === "text" ? "14rem" : "16rem";
    const fields = document.createElement("div");
    fields.className = "d-flex gap-1";
    if (type === "text") {
        fields.append(filterInput("search", column, "contains", labels.labelText, `${name}: ${labels.labelText}`));
    } else {
        const [from, to] = type === "date"
            ? [labels.labelFrom, labels.labelTo]
            : [labels.labelMin, labels.labelMax];
        fields.append(
            filterInput(type, column, "min", from, `${name}: ${from}`),
            filterInput(type, column, "max", to, `${name}: ${to}`),
        );
    }
    const clear = document.createElement("button");
    clear.type = "button";
    clear.className = "btn btn-link btn-sm p-0 mt-1";
    clear.textContent = labels.labelClear;
    menu.append(fields, clear);

    header.append(toggle, menu);

    // fixed: the .table-responsive wrapper would clip an absolutely positioned menu
    const dropdown = new bootstrap.Dropdown(toggle, {
        autoClose: "outside",
        popperConfig: (config) => ({ ...config, strategy: "fixed" }),
    });
    // Clicks in a header sort the table: keep them away from sortable-tablesort.
    // That also keeps them from Bootstrap's handler closing other open menus, so
    // close those here. (Bootstrap's opening handler runs before, during capture.)
    toggle.addEventListener("click", (event) => {
        event.stopPropagation();
        document.querySelectorAll(".table-filter-toggle.show").forEach((other) => {
            if (other !== toggle) bootstrap.Dropdown.getInstance(other)?.hide();
        });
    });
    menu.addEventListener("click", (event) => event.stopPropagation());
    toggle.addEventListener("shown.bs.dropdown", () => menu.querySelector("input").focus());
    menu.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
            dropdown.hide();
            toggle.focus();
        }
    });
    clear.addEventListener("click", () => {
        menu.querySelectorAll("input").forEach((input) => (input.value = ""));
        menu.dispatchEvent(new Event("input", { bubbles: true }));
    });
}

function addColumnFilters(table) {
    const headers = [...table.tHead.rows[0].cells];
    headers.forEach((header, column) => {
        const type = columnType(table, column);
        if (type) filterMenu(table, header, column, type);
    });

    const hint = document.querySelector(`[data-table-filter-hint="${table.id}"]`);
    table.tHead.addEventListener("input", () => {
        const filters = [...table.tHead.querySelectorAll(".dropdown-menu input")]
            .filter((input) => input.value.trim() !== "")
            .map((input) => ({
                column: Number(input.dataset.column),
                operation: input.dataset.operation,
                type: input.type,
                value: input.type === "number" ? Number(input.value) : input.value.trim().toLowerCase(),
            }));
        // look up the body on every input: sorting replaces the <tbody>
        for (const row of table.tBodies[0].rows) {
            row.hidden = !filters.every((filter) => matches(row.cells[filter.column], filter));
        }
        // mark filtered columns
        headers.forEach((header, column) => {
            const icon = header.querySelector(".table-filter-toggle i");
            if (!icon) return;
            const active = filters.some((filter) => filter.column === column);
            icon.className = active ? "bi bi-funnel-fill text-tanzquotient" : "bi bi-funnel";
        });
        // footer rows hold totals of all rows, so mark them while filtering
        table.tFoot?.classList.toggle("opacity-50", filters.length > 0);
        hint?.classList.toggle("d-none", filters.length === 0);
    });
}

function matches(cell, filter) {
    if (!cell) return false;
    if (filter.operation === "contains") {
        return cell.textContent.toLowerCase().includes(filter.value);
    }
    let value;
    if (filter.type === "date") {
        // ISO dates (YYYY-MM-DD) compare correctly as strings
        value = cell.dataset.date;
        if (value === undefined) return false;
    } else {
        if (cellValue(cell) === "") return false;
        value = Number(cellValue(cell));
    }
    return filter.operation === "min" ? value >= filter.value : value <= filter.value;
}

// make sortable headers reachable and usable with the keyboard
function makeHeadersKeyboardSortable(table) {
    table.tHead.rows[0].querySelectorAll("th:not(.no-sort)").forEach((th) => {
        th.tabIndex = 0;
        th.addEventListener("keydown", (event) => {
            // ignore keys typed into the filter dropdown or on the filter icon
            if (event.target !== th) return;
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                th.click();
            }
        });
    });
}
