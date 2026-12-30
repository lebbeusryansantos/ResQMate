document.addEventListener("DOMContentLoaded", () => {
    const user = JSON.parse(localStorage.getItem("user"));
    if (!user || user.role !== "admin") {
        alert("Access Denied: Admin role required.");
        window.location.href = "../index.html";
        return;
    }

    const logsTableBody = document.querySelector("#logsTable tbody");
    const searchLog = document.getElementById("searchLog");
    const roleFilter = document.getElementById("roleFilter");
    const rowsPerPageSelect = document.getElementById("rowsPerPage");
    
    const prevPageBtn = document.getElementById("prevPageBtn");
    const nextPageBtn = document.getElementById("nextPageBtn");
    const pageIndicator = document.getElementById("pageIndicator");

    let allLogs = [];
    let filteredLogs = [];
    let currentPage = 1;
    let itemsPerPage = 10;

    loadLogs();

    async function loadLogs() {
        try {
            const response = await fetch(`${API_URL}/audit_logs`, {
                headers: {
                    'Authorization': `Bearer ${localStorage.getItem('token')}`
                }
            });
            
            if (response.status === 401 || response.status === 403) {
                alert("Unauthorized");
                window.location.href = "../index.html";
                return;
            }
            
            const logs = await response.json();
            allLogs = logs;
            applyFilters();
        } catch (error) {
            console.error("Failed to load audit logs", error);
        }
    }

    function applyFilters() {
        const query = searchLog.value.toLowerCase().trim();
        const role = roleFilter.value;

        filteredLogs = allLogs.filter(log => {
            const matchSearch = log.action_description.toLowerCase().includes(query) || 
                                log.user_name.toLowerCase().includes(query) ||
                                String(log.user_id).includes(query);
            const matchRole = (role === 'all' || log.user_role === role);
            return matchSearch && matchRole;
        });

        currentPage = 1;
        renderDOM();
    }

    function renderDOM() {
        logsTableBody.innerHTML = "";

        const totalFiltered = filteredLogs.length;
        const totalPages = Math.ceil(totalFiltered / itemsPerPage);
        
        if (totalFiltered === 0) {
            logsTableBody.innerHTML = `<tr><td colspan="6" style="text-align: center; color: #6b7280; padding: 20px;">No matching records found</td></tr>`;
            pageIndicator.textContent = `Showing 0 to 0 of 0 entries`;
            prevPageBtn.disabled = true;
            nextPageBtn.disabled = true;
            return;
        }

        const startIndex = (currentPage - 1) * itemsPerPage;
        let endIndex = startIndex + itemsPerPage;
        if (endIndex > totalFiltered) endIndex = totalFiltered;

        const paginated = filteredLogs.slice(startIndex, endIndex);

        paginated.forEach(log => {
            const roleClass = log.user_role === 'admin' ? 'role-admin' :
                              log.user_role === 'staff' ? 'role-staff' : 'role-user';
                              
            let formattedDate = "N/A";
            if (log.timestamp) {
                const dateObj = new Date(log.timestamp + "Z");
                formattedDate = dateObj.toLocaleString();
                if (formattedDate === "Invalid Date") {
                     const dateObj2 = new Date(log.timestamp);
                     formattedDate = dateObj2.toLocaleString();
                }
            }

            const tr = document.createElement("tr");

            const tdId = document.createElement("td");
            tdId.textContent = `#${log.id}`;

            const tdUserId = document.createElement("td");
            if (log.user_id) {
                tdUserId.textContent = `#${log.user_id}`;
            } else {
                const naSpan = document.createElement("span");
                naSpan.style.color = "gray";
                naSpan.textContent = "N/A";
                tdUserId.appendChild(naSpan);
            }

            const tdName = document.createElement("td");
            const strongName = document.createElement("strong");
            strongName.textContent = log.user_name || "—";
            tdName.appendChild(strongName);

            const tdRole = document.createElement("td");
            const roleSpan = document.createElement("span");
            roleSpan.className = `role-badge ${roleClass}`;
            roleSpan.textContent = String(log.user_role || "").replace("_", " ").toUpperCase();
            tdRole.appendChild(roleSpan);

            const tdAction = document.createElement("td");
            tdAction.textContent = log.action_description || "—";

            const tdDate = document.createElement("td");
            tdDate.textContent = formattedDate;

            tr.appendChild(tdId);
            tr.appendChild(tdUserId);
            tr.appendChild(tdName);
            tr.appendChild(tdRole);
            tr.appendChild(tdAction);
            tr.appendChild(tdDate);
            logsTableBody.appendChild(tr);
        });

        pageIndicator.textContent = `Showing ${startIndex + 1} to ${endIndex} of ${totalFiltered} entries`;
        prevPageBtn.disabled = currentPage === 1;
        nextPageBtn.disabled = currentPage === totalPages;
    }

    searchLog.addEventListener("input", applyFilters);
    roleFilter.addEventListener("change", applyFilters);
    
    rowsPerPageSelect.addEventListener("change", (e) => {
        itemsPerPage = parseInt(e.target.value);
        currentPage = 1;
        renderDOM();
    });

    prevPageBtn.addEventListener("click", () => {
        if (currentPage > 1) {
            currentPage--;
            renderDOM();
        }
    });

    nextPageBtn.addEventListener("click", () => {
        const totalPages = Math.ceil(filteredLogs.length / itemsPerPage);
        if (currentPage < totalPages) {
            currentPage++;
            renderDOM();
        }
    });
});
