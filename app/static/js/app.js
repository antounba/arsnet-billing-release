/* ARS NET Smart Billing - global UI behaviour (Alpine + HTMX glue) */
(function () {
  'use strict';

  function refreshIcons() { if (window.lucide) window.lucide.createIcons(); }

  // Indonesian thousands separator formatting (e.g. 150000 -> 150.000)
  window.formatRibuan = function (value) {
    if (value === null || value === undefined) return '';
    var digits = String(value).replace(/\D/g, '');
    if (!digits) return '';
    // Strip leading zeros except single '0'
    digits = digits.replace(/^0+(?=\d)/, '');
    return digits.replace(/\B(?=(\d{3})+(?!\d))/g, '.');
  };

  function applyMoneyFormat(el) {
    if (!el || !el.matches || !el.matches('input[data-money]')) return;
    var raw = el.value;
    var pos = el.selectionStart !== null ? el.selectionStart : raw.length;
    var digitsBefore = raw.slice(0, pos).replace(/\D/g, '').length;
    var formatted = window.formatRibuan(raw);
    if (formatted !== raw) {
      el.value = formatted;
      if (document.activeElement === el) {
        var newPos = 0, seen = 0;
        while (newPos < formatted.length && seen < digitsBefore) {
          if (/\d/.test(formatted[newPos])) seen++;
          newPos++;
        }
        try { el.setSelectionRange(newPos, newPos); } catch (e) {}
      }
    }
  }

  function initMoneyInputs(root) {
    var scope = root || document;
    scope.querySelectorAll('input[data-money]').forEach(function (el) {
      if (el.value) el.value = window.formatRibuan(el.value);
    });
  }

  // Global delegated listener so ANY modal/HTMX input[data-money] formats immediately on keystroke
  document.addEventListener('input', function (e) {
    if (e.target && e.target.matches && e.target.matches('input[data-money]')) {
      applyMoneyFormat(e.target);
    }
  });

  // Mobile swipe gesture for sidebar (swipe right from left edge to open, swipe left to close)
  (function () {
    var sx = 0, sy = 0, tracking = false;
    document.addEventListener('touchstart', function (e) {
      if (window.innerWidth >= 1024 || !e.touches || e.touches.length !== 1) return;
      sx = e.touches[0].clientX;
      sy = e.touches[0].clientY;
      tracking = true;
    }, { passive: true });
    document.addEventListener('touchend', function (e) {
      if (!tracking || !window.__layout || window.__layout.modalOpen) return;
      tracking = false;
      if (!e.changedTouches || !e.changedTouches.length) return;
      var dx = e.changedTouches[0].clientX - sx;
      var dy = Math.abs(e.changedTouches[0].clientY - sy);
      if (dy > 60) return;
      if (!window.__layout.mobileOpen && sx <= 40 && dx >= 60) {
        window.__layout.mobileOpen = true;
      } else if (window.__layout.mobileOpen && dx <= -55) {
        window.__layout.mobileOpen = false;
      }
    }, { passive: true });
  })();

  window.layout = function () {
    return {
      collapsed: localStorage.getItem('arsnet-sidebar') === 'collapsed',
      mobileOpen: false,
      dark: document.documentElement.classList.contains('dark'),
      modalOpen: false,
      toasts: [],
      confirm: { open: false, message: '', resolve: null },
      tip: { open: false, title: '', text: '' },
      _id: 0,

      init() {
        window.__layout = this;
        refreshIcons();
        initMoneyInputs(document);
      },
      openTip(title, text) {
        this.tip = { open: true, title: title || 'Tips & Panduan', text: text || '' };
        this.$nextTick(refreshIcons);
      },
      closeTip() { this.tip.open = false; },
      toggleCollapse() {
        this.collapsed = !this.collapsed;
        localStorage.setItem('arsnet-sidebar', this.collapsed ? 'collapsed' : 'expanded');
        this.$nextTick(refreshIcons);
      },
      toggleTheme() {
        this.dark = !this.dark;
        document.documentElement.classList.toggle('dark', this.dark);
        localStorage.setItem('arsnet-theme', this.dark ? 'dark' : 'light');
        document.dispatchEvent(new CustomEvent('themeChanged', { detail: { dark: this.dark } }));
      },
      openModal() { this.modalOpen = true; this.$nextTick(refreshIcons); },
      closeModal() {
        this.modalOpen = false;
        setTimeout(function () {
          var c = document.getElementById('modal-content');
          if (c && !window.__layout.modalOpen) c.innerHTML = '';
        }, 200);
      },
      toast(message, type) {
        var id = ++this._id;
        this.toasts.push({ id: id, message: message, type: type || 'info' });
        var self = this;
        setTimeout(function () { self.removeToast(id); }, type === 'error' ? 7000 : 4000);
      },
      removeToast(id) { this.toasts = this.toasts.filter(function (t) { return t.id !== id; }); },
      ask(message) {
        if (window.Swal) {
          var isDark = document.documentElement.classList.contains('dark');
          return window.Swal.fire({
            title: 'Peringatan Konfirmasi',
            text: message,
            icon: 'warning',
            showCancelButton: true,
            confirmButtonText: 'Ya, Lanjutkan',
            cancelButtonText: 'Batal',
            confirmButtonColor: '#E11D48',
            cancelButtonColor: isDark ? '#334155' : '#64748B',
            background: isDark ? '#0F172A' : '#FFFFFF',
            color: isDark ? '#E2E8F0' : '#0F172A',
            reverseButtons: true,
          }).then(function (res) { return !!res.isConfirmed; });
        }
        var self = this;
        return new Promise(function (resolve) {
          self.confirm = { open: true, message: message, resolve: resolve };
          self.$nextTick(refreshIcons);
        });
      },
      confirmAnswer(ok) {
        var r = this.confirm.resolve;
        this.confirm = { open: false, message: '', resolve: null };
        if (r) r(ok);
      },
    };
  };

  window.showToast = function (message, type) {
    if (window.__layout) window.__layout.toast(message, type);
  };

  // --- HTMX glue ---------------------------------------------------------
  document.addEventListener('showToast', function (e) {
    var d = e.detail || {};
    window.showToast(d.message || d.value || 'OK', d.type || 'success');
  });
  document.addEventListener('closeModal', function () {
    if (window.__layout) window.__layout.closeModal();
  });

  var initialised = false;
  document.addEventListener('DOMContentLoaded', init);
  if (document.body) init();
  function init() {
    if (initialised || !document.body) return;
    initialised = true;

    document.body.addEventListener('htmx:afterSwap', function (e) {
      if (e.detail.target && e.detail.target.id === 'modal-content') {
        if (e.detail.target.innerHTML.trim() !== '' && window.__layout) window.__layout.openModal();
      }
      refreshIcons();
      initMoneyInputs(e.detail.target || document);
    });
    document.body.addEventListener('htmx:afterSettle', function (e) {
      refreshIcons();
      initMoneyInputs(e.detail.target || document);
    });
    initMoneyInputs(document);

    // Custom confirm dialog for hx-confirm
    document.body.addEventListener('htmx:confirm', function (e) {
      var q = e.detail.question;
      if (!q || !window.__layout) return;
      e.preventDefault();
      window.__layout.ask(q).then(function (ok) { if (ok) e.detail.issueRequest(true); });
    });

    // Error state: show toast unless server already sent one
    document.body.addEventListener('htmx:responseError', function (e) {
      var xhr = e.detail.xhr;
      if (xhr.getResponseHeader('HX-Trigger') || xhr.getResponseHeader('HX-Redirect')) return;
      window.showToast('Terjadi kesalahan (' + xhr.status + '). Silakan coba lagi.', 'error');
    });
    document.body.addEventListener('htmx:sendError', function () {
      window.showToast('Tidak dapat terhubung ke server. Periksa koneksi.', 'error');
    });
  }

  // Theme-aware chart defaults
  window.chartColors = function () {
    var dark = document.documentElement.classList.contains('dark');
    return {
      grid: dark ? 'rgba(148,163,184,0.12)' : 'rgba(100,116,139,0.12)',
      text: dark ? '#94A3B8' : '#64748B',
    };
  };
})();
