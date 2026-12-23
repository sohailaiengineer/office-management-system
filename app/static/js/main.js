/**
 * Office Management System (OMS) — Enterprise Client JavaScript
 */

document.addEventListener('DOMContentLoaded', () => {
    // 1. Initialize Bootstrap Tooltips
    if (typeof bootstrap !== 'undefined' && bootstrap.Tooltip) {
        const tooltipTriggerList = [].slice.call(document.querySelectorAll('[data-bs-toggle="tooltip"]'));
        tooltipTriggerList.map(el => new bootstrap.Tooltip(el));
    }

    // 2. Auto-dismiss Flash Alerts after 5 seconds
    const alerts = document.querySelectorAll('.alert-dismissible');
    alerts.forEach(alertEl => {
        setTimeout(() => {
            if (typeof bootstrap !== 'undefined' && bootstrap.Alert) {
                const bsAlert = bootstrap.Alert.getOrCreateInstance(alertEl);
                bsAlert.close();
            }
        }, 5000);
    });

    // 3. Confirm Delete / Purge Dialogs
    const deleteForms = document.querySelectorAll('.confirm-delete-form');
    deleteForms.forEach(form => {
        form.addEventListener('submit', (e) => {
            const message = form.getAttribute('data-confirm-message') || 'Are you sure you want to move this record to the Recycle Bin?';
            if (!confirm(message)) {
                e.preventDefault();
            }
        });
    });

    // 4. Quick Table Search Filter
    const quickSearchInput = document.getElementById('tableQuickSearch');
    if (quickSearchInput) {
        quickSearchInput.addEventListener('keyup', function () {
            const value = this.value.toLowerCase();
            const tableRows = document.querySelectorAll('.table-searchable tbody tr');
            tableRows.forEach(row => {
                const text = row.textContent.toLowerCase();
                row.style.display = text.indexOf(value) > -1 ? '' : 'none';
            });
        });
    }

    // 5. Collapsible Left Sidebar (Desktop) & Responsive Drawer (Mobile)
    const appWrapper = document.getElementById('app-wrapper');
    const sidebarToggle = document.getElementById('sidebarToggle');
    const sidebarCloseBtn = document.getElementById('sidebarCloseBtn');
    const sidebarBackdrop = document.getElementById('sidebarBackdrop');
    const STORAGE_KEY = 'oms_sidebar_collapsed';
    const DESKTOP_BP = 992;

    const isDesktop = () => window.innerWidth >= DESKTOP_BP;

    // Restore saved desktop sidebar preference
    if (appWrapper && isDesktop()) {
        try {
            if (localStorage.getItem(STORAGE_KEY) === 'true') {
                appWrapper.classList.add('sidebar-collapsed');
            }
        } catch (err) {
            // ignore storage errors in restricted browsing modes
        }
    }

    const updateToggleAria = () => {
        if (!sidebarToggle || !appWrapper) return;
        const expanded = isDesktop()
            ? !appWrapper.classList.contains('sidebar-collapsed')
            : appWrapper.classList.contains('sidebar-mobile-open');
        sidebarToggle.setAttribute('aria-expanded', String(expanded));
    };

    const closeMobileDrawer = () => {
        if (appWrapper) {
            appWrapper.classList.remove('sidebar-mobile-open');
            document.body.style.overflow = '';
            updateToggleAria();
        }
    };

    if (sidebarToggle && appWrapper) {
        sidebarToggle.addEventListener('click', (e) => {
            e.stopPropagation();
            if (isDesktop()) {
                appWrapper.classList.toggle('sidebar-collapsed');
                try {
                    localStorage.setItem(STORAGE_KEY, appWrapper.classList.contains('sidebar-collapsed'));
                } catch (err) {
                    // ignore storage errors
                }
            } else {
                const willOpen = !appWrapper.classList.contains('sidebar-mobile-open');
                appWrapper.classList.toggle('sidebar-mobile-open', willOpen);
                document.body.style.overflow = willOpen ? 'hidden' : '';
            }
            updateToggleAria();
        });
    }

    if (sidebarCloseBtn) {
        sidebarCloseBtn.addEventListener('click', closeMobileDrawer);
    }

    if (sidebarBackdrop) {
        sidebarBackdrop.addEventListener('click', closeMobileDrawer);
    }

    // Close mobile drawer when pressing Escape
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && appWrapper && appWrapper.classList.contains('sidebar-mobile-open')) {
            closeMobileDrawer();
        }
    });

    // Clean up mobile drawer state if viewport resizes to desktop
    window.addEventListener('resize', () => {
        if (isDesktop() && appWrapper && appWrapper.classList.contains('sidebar-mobile-open')) {
            closeMobileDrawer();
        }
        updateToggleAria();
    });

    updateToggleAria();
});

// JSON Modal Viewer for Audit Logs
function viewAuditJson(title, jsonString) {
    const modalTitle = document.getElementById('auditModalTitle');
    const modalBody = document.getElementById('auditModalBody');
    if (modalTitle && modalBody) {
        modalTitle.textContent = title;
        try {
            const parsed = JSON.parse(jsonString);
            modalBody.textContent = JSON.stringify(parsed, null, 2);
        } catch (e) {
            modalBody.textContent = jsonString || 'No data recorded.';
        }
        const modal = new bootstrap.Modal(document.getElementById('auditDetailModal'));
        modal.show();
    }
}
