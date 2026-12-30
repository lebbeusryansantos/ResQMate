var API_BASE_URL = window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost" ? "http://127.0.0.1:8000" : "https://resqmate-backend.onrender.com";

let docsData = [];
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
    const endIdx = Math.min(startIdx + itemsPerPage, dataArray.length);
    const slicedData = dataArray.slice(startIdx, endIdx);
    
    if (prevBtn) {
        prevBtn.disabled = currentPage === 1;
        prevBtn.style.cursor = currentPage === 1 ? "not-allowed" : "pointer";
        if (currentPage === 1) prevBtn.classList.add("disabled-btn");
        else prevBtn.classList.remove("disabled-btn");
    }
    
    if (nextBtn) {
        nextBtn.disabled = currentPage >= totalPages || dataArray.length === 0;
        nextBtn.style.cursor = nextBtn.disabled ? "not-allowed" : "pointer";
        if (nextBtn.disabled) nextBtn.classList.add("disabled-btn");
        else nextBtn.classList.remove("disabled-btn");
    }
    
    if (indicator) {
        if (dataArray.length === 0) {
            indicator.textContent = 'Showing 0 to 0 of 0 entries';
        } else {
            indicator.textContent = `Showing ${startIdx + 1} to ${endIdx} of ${dataArray.length} entries`;
        }
    }
    
    renderCallback(slicedData);
}

function updatePagination() {
    applyFilters();
}

document.addEventListener("DOMContentLoaded", () => {
    loadDocumentations();

    document.getElementById("prevPageBtn")?.addEventListener("click", () => {
        if (currentPage > 1) {
            currentPage--;
            updatePagination();
        }
    });
    
    document.getElementById("nextPageBtn")?.addEventListener("click", () => {
        currentPage++;
        updatePagination();
    });

    document.getElementById("rowsPerPage")?.addEventListener("change", (e) => {
        itemsPerPage = parseInt(e.target.value, 10);
        currentPage = 1;
        applyFilters();
    });

    document.getElementById("docSearch")?.addEventListener("input", () => {
        currentPage = 1;
        applyFilters();
    });
    
    document.getElementById("statusFilter")?.addEventListener("change", () => {
        currentPage = 1;
        applyFilters();
    });
});

async function loadDocumentations() {
    const tbody = document.getElementById("documentationTableBody");
    tbody.innerHTML = `<tr><td colspan="8">Loading...</td></tr>`;

    try {
        const response = await fetch(`${API_BASE_URL}/delivery-documentations/`, {
            headers: { Authorization: `Bearer ${localStorage.getItem("token")}` }
        });
        if (!response.ok) throw new Error("Failed to load documentations");

        docsData = await response.json();
        applyFilters();
    } catch (error) {
        console.error("Error loading documentations:", error);
        tbody.innerHTML = `<tr><td colspan="8">Error loading data.</td></tr>`;
    }
}

function applyFilters() {
    const searchValue = (document.getElementById("docSearch")?.value || "").toLowerCase();
    const statusValue = (document.getElementById("statusFilter")?.value || "all").toLowerCase();

    const filtered = docsData.filter(doc => {
        const matchesSearch = JSON.stringify(doc).toLowerCase().includes(searchValue);
        const matchesStatus = statusValue === "all" || (doc.status || "").toLowerCase() === statusValue;
        
        return matchesSearch && matchesStatus;
    });

    setupPagination(filtered, renderDocsDOM);
}

function renderDocsDOM(data) {
    const tbody = document.getElementById("documentationTableBody");
    tbody.innerHTML = "";

    if (data.length === 0) {
        tbody.innerHTML = `<tr><td colspan="8" class="text-center" style="text-align:center;padding:30px;color:#9ca3af;">No matching records found.</td></tr>`;
        return;
    }

    data.forEach(doc => {
        let statusBadge = "rq-badge-medium";
        if (doc.status === "approved") {
            statusBadge = "rq-badge-approved";
        } else if (doc.status === "rejected") {
            statusBadge = "rq-badge-rejected";
        } else if (doc.status === "pending_review") {
            statusBadge = "rq-badge-pending";
        }

        const tr = document.createElement("tr");

        const tdId = document.createElement("td");
        const strongId = document.createElement("strong");
        strongId.textContent = `#DOC${doc.documentation_id}`;
        tdId.appendChild(strongId);

        const tdReq = document.createElement("td");
        tdReq.textContent = `Dist #${doc.request_id}`;

        const tdStaff = document.createElement("td");
        tdStaff.textContent = doc.staff_name || "—";

        const tdRemarks = document.createElement("td");
        const remarksBtn = document.createElement("button");
        remarksBtn.className = "btn-secondary";
        remarksBtn.style.padding = "4px 8px";
        remarksBtn.style.fontSize = "0.8rem";
        remarksBtn.textContent = "View";
        remarksBtn.addEventListener("click", () => viewRemarks(doc.remarks || ""));
        tdRemarks.appendChild(remarksBtn);

        const tdProof = document.createElement("td");
        let safeProofHref = null;
        if (doc.file_path) {
            try {
                const parsedUrl = new URL(String(doc.file_path).trim());
                if (parsedUrl.protocol === "http:" || parsedUrl.protocol === "https:") {
                    safeProofHref = parsedUrl.href;
                }
            } catch (_) {
                safeProofHref = null;
            }
        }
        if (safeProofHref) {
            const link = document.createElement("a");
            link.href = safeProofHref;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.className = "btn-secondary";
            link.style.padding = "4px 8px";
            link.style.fontSize = "0.8rem";
            link.style.textDecoration = "none";
            const fileIcon = document.createElement("i");
            fileIcon.className = "fa-solid fa-file";
            link.appendChild(fileIcon);
            link.appendChild(document.createTextNode(" View File"));
            tdProof.appendChild(link);
        } else {
            tdProof.textContent = "—";
        }

        const tdStatus = document.createElement("td");
        const statusSpan = document.createElement("span");
        statusSpan.className = `rq-badge ${statusBadge}`;
        statusSpan.textContent = (doc.status || "—").replace(/_/g, " ").toUpperCase();
        tdStatus.appendChild(statusSpan);

        const tdSubmitted = document.createElement("td");
        tdSubmitted.textContent = doc.submitted_at ? new Date(doc.submitted_at).toLocaleString() : "—";

        const tdActions = document.createElement("td");
        tdActions.style.display = "flex";
        tdActions.style.gap = "5px";
        tdActions.style.flexWrap = "wrap";
        tdActions.style.justifyContent = "center";

        if (doc.status === "pending_review") {
            const approveBtn = document.createElement("button");
            approveBtn.className = "rq-btn-approve";
            approveBtn.style.padding = "6px 12px";
            approveBtn.style.marginRight = "5px";
            approveBtn.textContent = "Approve";
            approveBtn.addEventListener("click", () => updateDocStatus(doc.documentation_id, "approve"));

            const rejectBtn = document.createElement("button");
            rejectBtn.className = "rq-btn-reject";
            rejectBtn.style.padding = "6px 12px";
            rejectBtn.textContent = "Reject";
            rejectBtn.addEventListener("click", () => updateDocStatus(doc.documentation_id, "reject"));

            tdActions.appendChild(approveBtn);
            tdActions.appendChild(rejectBtn);
        } else if (doc.status === "approved") {
            const completedSpan = document.createElement("span");
            completedSpan.style.color = "#10b981";
            completedSpan.style.fontWeight = "500";
            const checkIcon = document.createElement("i");
            checkIcon.className = "fas fa-check-circle me-1";
            completedSpan.appendChild(checkIcon);
            completedSpan.appendChild(document.createTextNode(" COMPLETED"));
            tdActions.appendChild(completedSpan);
        } else if (doc.status === "rejected") {
            const rejectedSpan = document.createElement("span");
            rejectedSpan.style.color = "#ef4444";
            rejectedSpan.style.fontWeight = "500";
            const timesIcon = document.createElement("i");
            timesIcon.className = "fas fa-times-circle me-1";
            rejectedSpan.appendChild(timesIcon);
            rejectedSpan.appendChild(document.createTextNode(" REJECTED"));
            tdActions.appendChild(rejectedSpan);
        } else {
            tdActions.textContent = "—";
        }

        tr.appendChild(tdId);
        tr.appendChild(tdReq);
        tr.appendChild(tdStaff);
        tr.appendChild(tdRemarks);
        tr.appendChild(tdProof);
        tr.appendChild(tdStatus);
        tr.appendChild(tdSubmitted);
        tr.appendChild(tdActions);
        tbody.appendChild(tr);
    });
}

async function updateDocStatus(doc_id, action) {
    if (!confirm(`Are you sure you want to ${action} this documentation?`)) return;

    try {
        const response = await fetch(`${API_BASE_URL}/delivery-documentations/${doc_id}/${action}`, {
            method: "PUT",
            headers: {
                "Content-Type": "application/json",
                Authorization: `Bearer ${localStorage.getItem("token")}`
            }
        });

        if (!response.ok) {
            throw new Error(`Failed to ${action} documentation`);
        }

        alert(`Documentation successfully ${action}d.`);
        loadDocumentations();
    } catch (error) {
        console.error(error);
        alert(`Error: ${error.message}`);
    }
}

function viewRemarks(remarks) {
    document.getElementById("remarksContent").textContent = remarks || "No remarks provided.";
    document.getElementById("remarksModal")?.classList.add("show");
}

document.getElementById("closeRemarksModal")?.addEventListener("click", () => {
    document.getElementById("remarksModal")?.classList.remove("show");
});

document.getElementById("remarksModal")?.addEventListener("click", e => {
    if (e.target === document.getElementById("remarksModal")) {
        document.getElementById("remarksModal")?.classList.remove("show");
    }
});
