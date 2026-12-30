var API_BASE_URL = window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost" ? "http://127.0.0.1:8000" : "https://resqmate-backend.onrender.com";
var API_URL = `${API_BASE_URL}/resources`;

let currentPage = 1;
let itemsPerPage = 10;

function setupPagination(dataArray, renderCallback) {
    const prevBtn = document.getElementById("prevPageBtn");
    const nextBtn = document.getElementById("nextPageBtn");
    const indicator = document.getElementById("pageIndicator");
    
    const totalPages = Math.ceil(dataArray.length / itemsPerPage) || 1;
    if (currentPage > totalPages) currentPage = totalPages;
    if (currentPage < 1) currentPage = 1;
    
    const startIdx = (currentPage - 1) * itemsPerPage;
    const endIdx = startIdx + itemsPerPage;
    const slicedData = dataArray.slice(startIdx, endIdx);
    
    if (prevBtn) {
        prevBtn.disabled = currentPage === 1;
        prevBtn.style.cursor = currentPage === 1 ? "not-allowed" : "pointer";
        if (currentPage === 1) prevBtn.classList.add("disabled-btn");
        else prevBtn.classList.remove("disabled-btn");
    }
    
    if (nextBtn) {
        nextBtn.disabled = currentPage === totalPages;
        nextBtn.style.cursor = currentPage === totalPages ? "not-allowed" : "pointer";
        if (currentPage === totalPages) nextBtn.classList.add("disabled-btn");
        else nextBtn.classList.remove("disabled-btn");
    }
    
    if (indicator) {
        const startItem = (currentPage - 1) * itemsPerPage + 1;
        const endItem = Math.min(currentPage * itemsPerPage, dataArray.length);
        const totalItems = dataArray.length;
        if (totalItems === 0) {
            indicator.textContent = `Showing 0 to 0 of 0 entries`;
        } else {
            indicator.textContent = `Showing ${startItem} to ${endItem} of ${totalItems} entries`;
        }
    }
    
    renderCallback(slicedData);
}

document.addEventListener("DOMContentLoaded", () => {
    document.getElementById("prevPageBtn")?.addEventListener("click", () => {
        if (currentPage > 1) {
            currentPage--;
            if (typeof updatePagination === "function") updatePagination();
        }
    });
    
    document.getElementById("nextPageBtn")?.addEventListener("click", () => {
        currentPage++;
        if (typeof updatePagination === "function") updatePagination();
    });
    document.getElementById("rowsPerPage")?.addEventListener("change", (e) => {
        itemsPerPage = parseInt(e.target.value, 10);
        currentPage = 1;
        if (typeof updatePagination === "function") updatePagination();
    });

});


const resourceTableBody = document.querySelector("#resourcesTable tbody");
const resourceForm = document.getElementById("resourceForm");
const resourceModal = document.getElementById("resourceModal");
const modalTitle = document.getElementById("modalTitle");
const locationSelect = document.getElementById("resourceLocation");
const customLocation = document.getElementById("customLocation");
const unitSelect = document.getElementById("resourceUnit");
const customUnit = document.getElementById("customUnit");
const categorySelect = document.getElementById("resourceCategory");
const customCategory = document.getElementById("customCategory");

let editingResourceId = null;
let currentStock = 0;

/* ==================================
   LOAD RESOURCES
================================== */
async function loadResources() {
    try {
        const response = await fetch(API_URL, {
            headers: {
                'Authorization': `Bearer ${localStorage.getItem('token')}`,
                'Content-Type': 'application/json'
            }
        });
        const resources = await response.json();
        updateStats(resources);
        renderTable(resources);
    } catch (error) {
        console.error("Failed to load resources", error);
    }
}

/* ==================================
   RENDER TABLE
================================== */
let currentData = [];
function renderTable(resources) {
    currentData = resources;
    currentPage = 1;
    setupPagination(currentData, renderTableDOM);
}
function updatePagination() {
    setupPagination(currentData, renderTableDOM);
}

function renderTableDOM(resources) {

    resourceTableBody.innerHTML = "";

    if (resources.length === 0) {
        resourceTableBody.innerHTML = `
            <tr><td colspan="12" class="text-center" style="text-align:center;padding:30px;color:#9ca3af;">No matching records found.</td></tr>`;
        return;
    }

    resources.forEach(resource => {

        const qty = parseInt(resource.quantity_available) || 0;
        const maxStock = parseInt(resource.max_stock) || 100;

        const stockPercentage =
            maxStock > 0
                ? (qty / maxStock) * 100
                : 0;

        const isDepleted = qty <= 0;

        const badge =
            isDepleted
                ? "rq-badge-inactive"
                : stockPercentage <= 30
                    ? "rq-badge-medium"
                    : "rq-badge-active";

        const statusTxt =
            isDepleted
                ? "Depleted"
                : stockPercentage <= 30
                    ? "Low Stock"
                    : "Available";

        const rowClass =
            isDepleted
                ? "resource-depleted"
                : "";

        const tr = document.createElement("tr");
        if (rowClass) tr.className = rowClass;
        tr.dataset.id = String(resource.resource_id);

        const tdId = document.createElement("td");
        const strongId = document.createElement("strong");
        strongId.textContent = `#${resource.resource_id}`;
        tdId.appendChild(strongId);

        const tdName = document.createElement("td");
        tdName.textContent = resource.resource_name || "—";

        const tdCategory = document.createElement("td");
        tdCategory.textContent = resource.category || "Other";

        const tdCol4 = document.createElement("td");
        tdCol4.textContent = `${maxStock} ${resource.unit || ""}`.trim();

        const tdCol5 = document.createElement("td");
        tdCol5.textContent = `${qty} ${resource.unit || ""}`.trim();

        const tdLocation = document.createElement("td");
        tdLocation.textContent = resource.location || "—";

        const tdStatus = document.createElement("td");
        const statusSpan = document.createElement("span");
        statusSpan.className = `rq-badge ${badge}`;
        statusSpan.textContent = statusTxt;
        tdStatus.appendChild(statusSpan);

        const tdActions = document.createElement("td");

        const editBtn = document.createElement("button");
        editBtn.className = "action-btn edit-btn";
        const penIcon = document.createElement("i");
        penIcon.className = "fa-solid fa-pen";
        editBtn.appendChild(penIcon);
        editBtn.addEventListener("click", () => {
            editResource(
                resource.resource_id,
                resource.resource_name || "",
                resource.category || "Other",
                qty,
                resource.max_stock || 100,
                resource.unit || "units",
                resource.location || ""
            );
        });

        const deleteBtn = document.createElement("button");
        deleteBtn.className = "action-btn delete-btn";
        const trashIcon = document.createElement("i");
        trashIcon.className = "fa-solid fa-trash";
        deleteBtn.appendChild(trashIcon);
        deleteBtn.addEventListener("click", () => deleteResource(resource.resource_id));

        const truckBtn = document.createElement("button");
        const truckIcon = document.createElement("i");
        truckIcon.className = "fa-solid fa-truck";
        truckBtn.appendChild(truckIcon);
        if (isDepleted) {
            truckBtn.className = "action-btn disabled-btn";
            truckBtn.disabled = true;
            truckBtn.title = "Resource is depleted";
        } else {
            truckBtn.className = "action-btn distribute-btn";
            truckBtn.addEventListener("click", () => openDistributeModal(resource.resource_id));
        }

        tdActions.appendChild(editBtn);
        tdActions.appendChild(document.createTextNode(" "));
        tdActions.appendChild(deleteBtn);
        tdActions.appendChild(document.createTextNode(" "));
        tdActions.appendChild(truckBtn);

        tr.appendChild(tdId);
        tr.appendChild(tdName);
        tr.appendChild(tdCategory);
        tr.appendChild(tdCol4);
        tr.appendChild(tdCol5);
        tr.appendChild(tdLocation);
        tr.appendChild(tdStatus);
        tr.appendChild(tdActions);

        resourceTableBody.appendChild(tr);
    });
}

/* ==================================
   UPDATE STATS
================================== */
function updateStats(resources) {

    const total = resources.length;

    const available = resources.filter(resource => {

        const qty =
            parseInt(resource.quantity_available) || 0;

        const maxStock =
            parseInt(resource.max_stock) || 100;

        const stockPercentage =
            maxStock > 0
                ? (qty / maxStock) * 100
                : 0;

        return qty > 0 && stockPercentage > 30;

    }).length;

    const lowStock = resources.filter(resource => {

        const qty =
            parseInt(resource.quantity_available) || 0;

        const maxStock =
            parseInt(resource.max_stock) || 100;

        const stockPercentage =
            maxStock > 0
                ? (qty / maxStock) * 100
                : 0;

        return qty > 0 && stockPercentage <= 30;

    }).length;

    const depleted = resources.filter(resource =>
        (parseInt(resource.quantity_available) || 0) <= 0
    ).length;

    document.getElementById("totalResources").textContent =
        total;

    document.getElementById("availableResources").textContent =
        available;

    document.getElementById("lowStockResources").textContent =
        lowStock;

    document.getElementById("depletedResources").textContent =
        depleted;
}

/* ==================================
   OPEN ADD MODAL
================================== */
document.getElementById(
    "addResourceBtn"
).addEventListener("click", () => {

    editingResourceId = null;
    currentStock = 0;

    modalTitle.textContent =
        "Add Resource";

    resourceForm.reset();

    document.getElementById("currentStock").value = 0;
    document.getElementById("addStock").value = 0;
    document.getElementById("resourceMaxStock").value = 100;

    customLocation.style.display =
        "none";

    if (customUnit) {
        customUnit.style.display =
            "none";

        customUnit.value = "";
    }

    if (customCategory) {
        customCategory.style.display = "none";
        customCategory.value = "";
        categorySelect.value = "Food";
    }

    resourceModal.classList.add(
        "show"
    );

});

/* ==================================
   LOCATION DROPDOWN
================================== */
if (locationSelect) {
    locationSelect.addEventListener("change", () => {
        const isOther = locationSelect.value === "other";
        customLocation.style.display = isOther ? "block" : "none";
        customLocation.required = isOther;
        if (!isOther) customLocation.value = "";
    });
}

if (categorySelect) {
    categorySelect.addEventListener("change", () => {
        const isOther = categorySelect.value === "Other";
        if (customCategory) {
            customCategory.style.display = isOther ? "block" : "none";
            customCategory.required = isOther;
            if (!isOther) customCategory.value = "";
        }
    });
}

/* ==================================
   SAVE RESOURCE
================================== */
resourceForm.addEventListener("submit", async (e) => {

    e.preventDefault();

    const resource_name = document.getElementById("resourceName").value.trim();
    let category = document.getElementById("resourceCategory").value;
    if (category === "Other" && customCategory) {
        category = customCategory.value.trim();
    }
    const max_stock = parseInt(document.getElementById("resourceMaxStock").value);

    let quantity_available = 0;

    const addStock =
        parseInt(
            document.getElementById("addStock").value
        ) || 0;

    if (editingResourceId === null) {

        quantity_available = addStock;

    } else {

        quantity_available =
            currentStock + addStock;

    }

    let unit =
        unitSelect.value;

    if (unit === "other") {

        unit =
            customUnit.value.trim();

    }

    let location = locationSelect.value === "other"
        ? customLocation.value.trim()
        : locationSelect.value;

    if (!resource_name || isNaN(quantity_available) || isNaN(max_stock)) {
        alert("Please fill in all required fields.");
        return;
    }

    const submitBtn = resourceForm.querySelector('button[type="submit"]');
    let originalText = "Save";
    if (submitBtn) {
        originalText = submitBtn.textContent;
        submitBtn.disabled = true;
        submitBtn.textContent = "Processing...";
    }

    try {
        if (editingResourceId === null) {
            // CREATE
            const url =
                `${API_URL}/create?resource_name=${encodeURIComponent(resource_name)}
                &category=${encodeURIComponent(category)}
                &quantity_available=${quantity_available}
                &max_stock=${max_stock}
                &unit=${encodeURIComponent(unit)}
                &location=${encodeURIComponent(location)}`;
            const res = await fetch(url, {
                method: "POST", headers: {
                    'Authorization': `Bearer ${localStorage.getItem('token')}`,
                    'Content-Type': 'application/json'
                }
            });
            if (!res.ok) { const err = await res.json(); alert(err.detail || "Failed to add resource."); return; }

       } else {

            const url =
                `${API_URL}/${editingResourceId}?resource_name=${encodeURIComponent(resource_name)}&category=${encodeURIComponent(category)}&quantity_available=${quantity_available}&max_stock=${max_stock}&unit=${encodeURIComponent(unit)}&location=${encodeURIComponent(location)}`;

            const res = await fetch(url, {
                method: "PUT",
                headers: {
                    'Authorization': `Bearer ${localStorage.getItem('token')}`,
                    'Content-Type': 'application/json'
                }
            });

            if (!res.ok) {
                const err = await res.json();
                alert(err.detail || "Failed to update resource.");
                return;
            }
        }

        resourceModal.classList.remove("show");
        loadResources();

    } catch (error) {
        console.error(error);
        alert("Request failed. Is the backend running?");
    } finally {
        if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.textContent = originalText;
        }
    }
});

/* ==================================
   EDIT RESOURCE
================================== */
window.editResource = function (
    id,
    name,
    category,
    quantity,
    max_stock,
    unit,
    location
) {
    editingResourceId = id;
    currentStock = quantity;

    modalTitle.textContent = "Edit Resource";
    document.getElementById("resourceName").value = name;
    
    const presetCategories = ["Food", "Water", "Shelter", "Medicine"];
    if (presetCategories.includes(category)) {
        document.getElementById("resourceCategory").value = category;
        if (customCategory) {
            customCategory.style.display = "none";
            customCategory.value = "";
        }
    } else {
        document.getElementById("resourceCategory").value = "Other";
        if (customCategory) {
            customCategory.style.display = "block";
            customCategory.value = category;
        }
    }

    document.getElementById("currentStock").value = quantity;
    document.getElementById("addStock").value = 0;
    document.getElementById("resourceMaxStock").value = max_stock;

    const presetUnits = [
        "pcs",
        "box",
        "pack",
        "gallon",
        "liter",
        "sack",
        "kit"
    ];

    if (
        presetUnits.includes(
            unit.toLowerCase()
        )
    ) {

        unitSelect.value =
            unit.toLowerCase();

        customUnit.style.display =
            "none";

        customUnit.value = "";

    } else {

        unitSelect.value =
            "other";

        customUnit.style.display =
            "block";

        customUnit.value =
            unit;

    }

    const presets = ["QC Warehouse", "Pasig Hub", "Marikina Depot"];
    if (presets.includes(location)) {
        locationSelect.value = location;
        customLocation.style.display = "none";
    } else {
        locationSelect.value = "other";
        customLocation.style.display = "block";
        customLocation.value = location;
    }

    resourceModal.classList.add("show");
};

/* ==================================
   DELETE RESOURCE
================================== */
window.deleteResource = async function (id) {
    const deleteModal = document.getElementById("deleteModal");
    if (deleteModal) {
        // Use the proper delete modal from the HTML
        deleteModal._targetId = id;
        deleteModal.classList.add("show");
    } else {
        if (!confirm("Delete this resource? This cannot be undone.")) return;
        await doDeleteResource(id);
    }
};

/* ==================================
   UNIT DROPDOWN
================================== */
if (unitSelect) {

    unitSelect.addEventListener("change", () => {

        const isOther =
            unitSelect.value === "other";

        customUnit.style.display =
            isOther ? "block" : "none";

        customUnit.required =
            isOther;

        if (!isOther) {
            customUnit.value = "";
        }

    });

}

async function doDeleteResource(id) {
    try {
        const res = await fetch(`${API_URL}/${id}`, {
            method: "DELETE", headers: {
                'Authorization': `Bearer ${localStorage.getItem('token')}`,
                'Content-Type': 'application/json'
            }
        });
        if (!res.ok) { const err = await res.json(); alert(err.detail || "Delete failed."); return; }
        loadResources();
    } catch (error) {
        console.error(error);
    }
}

/* ==================================
   DELETE MODAL BUTTONS
================================== */
document.getElementById("confirmDelete")?.addEventListener("click", async () => {
    const deleteModal = document.getElementById("deleteModal");
    await doDeleteResource(deleteModal._targetId);
    deleteModal.classList.remove("show");
});

document.getElementById("cancelDelete")?.addEventListener("click", () => {
    document.getElementById("deleteModal")?.classList.remove("show");
});

/* ==================================
   CLOSE MODAL
================================== */
document.getElementById("closeModal")?.addEventListener("click", () => resourceModal.classList.remove("show"));
document.getElementById("cancelModal")?.addEventListener("click", () => resourceModal.classList.remove("show"));

/* ==================================
   SEARCH + CATEGORY FILTER
================================== */
function applyFilters() {
    const searchValue = (document.getElementById("resourceSearch")?.value || "").toLowerCase();
    const categoryValue = (document.getElementById("categoryFilter")?.value || "all").toLowerCase();
    const statusValue = (document.getElementById("statusFilter")?.value || "all").toLowerCase();

    const filtered = resourcesData.filter(r => {
        const matchesSearch = JSON.stringify(r).toLowerCase().includes(searchValue);
        const category = (r.category || r.category_name || "").toLowerCase();
        const matchesCategory = categoryValue === "all" || category === categoryValue;
        
        const qty = parseInt(r.quantity) || 0;
        const maxStock = parseInt(r.max_stock) || 1;
        const stockPercentage = (qty / maxStock) * 100;
        const isDepleted = qty === 0;
        
        const statusTxt = isDepleted ? "depleted" : stockPercentage <= 30 ? "low stock" : "available";
        const matchesStatus = statusValue === "all" || statusTxt === statusValue;
        
        return matchesSearch && matchesCategory && matchesStatus;
    });

    currentPage = 1;
    renderTable(filtered);
}

document.getElementById("resourceSearch")?.addEventListener("input", applyFilters);
document.getElementById("categoryFilter")?.addEventListener("change", applyFilters);
document.getElementById("statusFilter")?.addEventListener("change", applyFilters);

/* ==================================
   INITIAL LOAD
================================== */
loadResources();
