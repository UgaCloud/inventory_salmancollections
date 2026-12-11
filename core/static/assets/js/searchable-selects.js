/*
 * Searchable product, category and unit dropdowns on every page, like the
 * product search on Record Sale (select2).
 *
 * A <select> is made searchable when its name, id or class mentions
 * product, category, unit or bottle (e.g. "product", "items-0-unit",
 * "expense_category", "price-base_unit", "quick-bottle"), or when it has
 * data-search. Opt out with data-no-search. Selects with the "select2"
 * class, or that their page set up with select2 itself, are left alone;
 * the theme's search-less dropdowns (script.js) are made searchable.
 * Hidden selects behind a page's own search picker are left alone too.
 *
 * Pages keep working unchanged:
 *  - a choice made in the search box fires a normal "change" event, so
 *    addEventListener('change') handlers and onchange="..." still run;
 *  - setting select.value from code, replacing the options, or opening a
 *    modal refreshes what the box shows;
 *  - in a modal the search list opens inside the modal, so it can be typed in.
 */
(function ($) {
    if (!$ || !$.fn || !$.fn.select2) return;

    const MATCH = /product|categor|unit|bottle/i;
    const ENHANCED = 'searchable-select';

    function wanted(el) {
        if (el.tagName !== 'SELECT' || el.dataset.noSearch !== undefined) return false;
        if (el.classList.contains(ENHANCED)) return false;
        if (el.classList.contains('select2') || el.classList.contains('js-example-basic-single')) return false;
        // Already set up by its page: leave it, unless it is only the theme's
        // no-search dropdown (script.js gives every .select minimumResultsForSearch -1)
        const own = $(el).data('select2');
        if (own && own.options.get('minimumResultsForSearch') !== -1) return false;
        if (el.closest('.dataTables_wrapper .dataTables_length')) return false;
        // A hidden select behind a page's own search picker (e.g. stock transfers)
        if (el.hidden || el.style.display === 'none' || el.classList.contains('d-none')
            || el.closest('.dropdown-search-container')) return false;
        if (el.dataset.search !== undefined) return true;
        return MATCH.test(`${el.name || ''} ${el.id || ''} ${el.className || ''}`);
    }

    // Show the select's current value in the search box (select2 only, no page handlers)
    function refresh(el) {
        if (el.classList.contains(ENHANCED)) $(el).trigger('change.select2');
    }

    // select2 announces a choice with jQuery's trigger('change'), which skips
    // handlers added with addEventListener. For our selects, send a real
    // change event instead: it reaches jQuery and plain handlers alike, once.
    const special = $.event.special.change || ($.event.special.change = {});
    const ownTrigger = special.trigger;
    special.trigger = function (event) {
        if (this.classList && this.classList.contains(ENHANCED) && !(event && event.namespace)) {
            this.dispatchEvent(new Event('change', { bubbles: true }));
            return false;
        }
        return ownTrigger ? ownTrigger.apply(this, arguments) : undefined;
    };

    const valueProp = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
    const indexProp = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'selectedIndex');

    function enhance(el) {
        if (!wanted(el)) return;
        const modal = el.closest('.modal');
        const empty = el.querySelector('option[value=""]');
        $(el).addClass(ENHANCED).select2({
            width: '100%',
            dropdownParent: modal ? $(modal) : $(document.body),
            placeholder: empty ? (empty.textContent.trim() || 'Search...') : undefined,
            allowClear: false,
        });
        // Values set from code show up in the box
        Object.defineProperty(el, 'value', {
            configurable: true,
            get() { return valueProp.get.call(this); },
            set(v) { valueProp.set.call(this, v); refresh(this); },
        });
        Object.defineProperty(el, 'selectedIndex', {
            configurable: true,
            get() { return indexProp.get.call(this); },
            set(v) { indexProp.set.call(this, v); refresh(this); },
        });
        // Options replaced from code (e.g. a product's units loaded after it is picked)
        new MutationObserver(() => refresh(el)).observe(el, { childList: true, subtree: true, attributes: true, attributeFilter: ['selected', 'disabled'] });
        if (el.form && !el.form.dataset.searchReset) {
            el.form.dataset.searchReset = '1';
            el.form.addEventListener('reset', () => setTimeout(() => el.form.querySelectorAll('.' + ENHANCED).forEach(refresh)));
        }
    }

    function scan(root) {
        if (root.nodeType !== 1) return;
        if (root.tagName === 'SELECT') enhance(root);
        else root.querySelectorAll('select').forEach(enhance);
    }

    $(function () {
      // After the theme's script.js and the page's own setup have run
      setTimeout(function () {
        scan(document.body);
        // Selects added later (new item rows, modals filled in by code)
        new MutationObserver(mutations => {
            for (const m of mutations) {
                m.addedNodes.forEach(node => {
                    if (node.nodeType === 1 && !node.closest('.select2-container')) scan(node);
                });
            }
        }).observe(document.body, { childList: true, subtree: true });
        // A modal's selects may have been filled in while it was hidden
        $(document).on('shown.bs.modal', '.modal', function () {
            this.querySelectorAll('.' + ENHANCED).forEach(refresh);
        });
      });
    });
})(window.jQuery);
