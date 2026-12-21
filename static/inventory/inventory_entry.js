/* Shared unified inventory-entry JS utilities:
 *   - window.InventoryEntry.bindPackCounter / setPackEntryMode / updatePackCounter / configurePackCounter / validatePackCounter
 *   - window.InventoryEntry.bindCameraScanner
 *   - window.InventoryEntry.enhanceSuggestionInputs / bindSuggestions / autofillSuggestedProduct
 */
(() => {
  const defaultToast = (message, type = "info") => {
    if (typeof window.shopToast === "function") {
      window.shopToast(message, type);
    } else if (type === "error") {
      console.error(message);
    } else {
      console.log(message);
    }
  };

  const DEFAULT_PACK_OPTIONS = {
    totalFieldName: "good_quantity",
    minTotal: 0,
    maxQuantity: 9999,
    maxUnitsPerPack: 1000,
    unitLabel: "on ground",
    singleLabel: "Quantity on ground (units)",
    singleHelp: "<strong>Sellable stock:</strong> Enter the quantity on ground in single units.",
    packHelp: "<strong>Sellable stock:</strong> Enter pack size, full packs, and any loose units.",
    allowZero: true,
    enforceLooseLtPack: false,
    toast: defaultToast,
  };

  const getPackOptions = (targetForm, overrides = {}) => ({
    ...DEFAULT_PACK_OPTIONS,
    ...(targetForm._inventoryPackOptions || {}),
    ...overrides,
  });

  function focusCountInput(targetForm) {
    const mode = targetForm.querySelector("[name=count_entry_mode]");
    const isPacks = mode && mode.value === "packs";
    const target = targetForm.querySelector(isPacks ? "[name=pack_count]" : "[name=loose_units]");
    if (target) {
      target.focus();
      target.select?.();
    }
  }

  function updatePackCounter(targetForm, overrides = {}) {
    const opts = getPackOptions(targetForm, overrides);
    const sizeField = targetForm.querySelector("[name=units_per_pack]");
    const packField = targetForm.querySelector("[name=pack_count]");
    const looseField = targetForm.querySelector("[name=loose_units]");
    const mode = targetForm.querySelector("[name=count_entry_mode]");
    const totalField = targetForm.querySelector(`[name="${opts.totalFieldName}"]`);
    const totalLabel = targetForm.querySelector("[data-pack-total]");
    if (!sizeField || !packField || !looseField || !mode || !totalField) return false;

    const isPacks = mode.value === "packs";
    const rawSize = sizeField.value.trim();
    const rawPack = packField.value.trim();
    const rawLoose = looseField.value.trim();
    const size = rawSize === "" ? null : Number(rawSize);
    const packs = rawPack === "" ? 0 : Number(rawPack);
    const loose = rawLoose === "" ? 0 : Number(rawLoose);

    const setStatus = (message, total = null, equation = "") => {
      if (!totalLabel) return;
      const headline = totalLabel.querySelector("strong");
      const calculation = totalLabel.querySelector(".pack-calculation");
      if (headline) {
        headline.textContent =
          total === null ? "Check quantities" : `${total} unit${total === 1 ? "" : "s"}`;
      }
      if (calculation) calculation.textContent = message || equation;
    };

    if (!isPacks) {
      if (!Number.isSafeInteger(loose) || loose < 0 || loose > opts.maxQuantity) {
        totalField.value = opts.allowZero ? "0" : "";
        setStatus(`Enter a whole number between ${opts.minTotal} and ${opts.maxQuantity.toLocaleString()}.`);
        return false;
      }
      if (!opts.allowZero && loose < opts.minTotal) {
        totalField.value = "";
        setStatus(`Enter at least ${opts.minTotal} unit${opts.minTotal === 1 ? "" : "s"}.`);
        return false;
      }
      totalField.value = String(loose);
      setStatus("", loose, `${loose} unit${loose === 1 ? "" : "s"} ${opts.unitLabel}`);
      return true;
    }

    if (size !== null && (!Number.isSafeInteger(size) || size < 2 || size > opts.maxUnitsPerPack)) {
      totalField.value = opts.allowZero ? "0" : "";
      setStatus(
        size > opts.maxUnitsPerPack
          ? `Units per pack cannot exceed ${opts.maxUnitsPerPack.toLocaleString()} (looks like a barcode scan). Switch to Single units or fix pack size.`
          : "Use a whole number of at least 2 units per pack."
      );
      return false;
    }
    const valid =
      size !== null &&
      Number.isSafeInteger(packs) &&
      packs >= 0 &&
      Number.isSafeInteger(loose) &&
      loose >= 0;
    if (!valid) {
      totalField.value = opts.allowZero ? "0" : "";
      setStatus(
        size === null
          ? "Enter how many units are in one full pack, or switch to Single units."
          : "Use non-negative whole numbers."
      );
      return false;
    }
    if (opts.enforceLooseLtPack && loose >= size) {
      totalField.value = opts.allowZero ? "0" : "";
      setStatus(`Loose units must be fewer than ${size}; add another full pack instead.`);
      return false;
    }
    const total = packs * size + loose;
    if (!Number.isSafeInteger(total) || total > opts.maxQuantity) {
      totalField.value = opts.allowZero ? "0" : "";
      setStatus(`Total stock cannot exceed ${opts.maxQuantity.toLocaleString()} units.`);
      return false;
    }
    if (!opts.allowZero && total < opts.minTotal) {
      totalField.value = "";
      setStatus(`Enter at least ${opts.minTotal} unit${opts.minTotal === 1 ? "" : "s"} in packs or loose units.`);
      return false;
    }
    totalField.value = String(total);
    const equation = `${packs} full pack${packs === 1 ? "" : "s"} × ${size} units + ${loose} loose = ${total} units`;
    setStatus("", total, equation);
    return true;
  }

  function setPackEntryMode(targetForm, desiredMode, { clearPackSize = false, preserveTotal = false } = {}) {
    const opts = getPackOptions(targetForm);
    const sizeWrap = targetForm.querySelector("[data-pack-size-wrap]");
    const packWrap = targetForm.querySelector("[data-pack-count-wrap]");
    const grid = targetForm.querySelector(".pack-count-grid");
    const looseLabel = targetForm.querySelector("[data-loose-label]");
    const help = targetForm.querySelector("[data-pack-help]");
    const sizeField = targetForm.querySelector("[name=units_per_pack]");
    const packField = targetForm.querySelector("[name=pack_count]");
    const looseField = targetForm.querySelector("[name=loose_units]");
    const mode = targetForm.querySelector("[name=count_entry_mode]");
    const clearField = targetForm.querySelector("[name=clear_units_per_pack]");
    if (!mode || !looseField || !packField || !sizeField) return;

    if (preserveTotal && desiredMode === "units" && mode.value === "packs") {
      const s = Number(sizeField.value.trim() || 0);
      const p = Number(packField.value.trim() || 0);
      const l = Number(looseField.value.trim() || 0);
      if (
        Number.isSafeInteger(s) &&
        s >= 2 &&
        s <= opts.maxUnitsPerPack &&
        Number.isSafeInteger(p) &&
        p >= 0 &&
        Number.isSafeInteger(l) &&
        l >= 0
      ) {
        looseField.value = String(Math.min(opts.maxQuantity, p * s + l));
      }
    }

    const isPacks = desiredMode === "packs";
    if (sizeWrap) sizeWrap.hidden = !isPacks;
    if (packWrap) packWrap.hidden = !isPacks;
    if (grid) grid.classList.toggle("is-single-mode", !isPacks);
    if (looseLabel) {
      looseLabel.textContent = isPacks ? "How many loose units?" : opts.singleLabel;
    }
    if (help) {
      help.innerHTML = isPacks ? opts.packHelp : opts.singleHelp;
    }
    mode.value = isPacks ? "packs" : "units";
    if (!isPacks) {
      packField.value = "0";
      if (clearPackSize) sizeField.value = "";
      if (clearField) clearField.value = clearPackSize ? "1" : "0";
    } else if (clearField) {
      clearField.value = "0";
    }
    targetForm.querySelectorAll(".pack-mode-btn[data-entry-mode]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.entryMode === mode.value);
    });
    updatePackCounter(targetForm);
  }

  function validatePackCounter(targetForm, overrides = {}) {
    const opts = getPackOptions(targetForm, overrides);
    if (updatePackCounter(targetForm, overrides)) return true;
    opts.toast("Check the quantities or switch to Single units.", "error");
    const mode = targetForm.querySelector("[name=count_entry_mode]");
    const packs = targetForm.querySelector("[name=pack_count]");
    const size = targetForm.querySelector("[name=units_per_pack]");
    const loose = targetForm.querySelector("[name=loose_units]");
    if (
      mode &&
      mode.value === "packs" &&
      size &&
      !size.disabled &&
      (!size.value || Number(size.value) < 2 || Number(size.value) > opts.maxUnitsPerPack)
    ) {
      size.focus();
    } else if (mode && mode.value === "packs" && packs) {
      packs.focus();
    } else if (loose) {
      loose.focus();
    }
    return false;
  }

  function bindPackCounter(targetForm, options = {}) {
    if (!targetForm) return;
    targetForm._inventoryPackOptions = {
      ...DEFAULT_PACK_OPTIONS,
      ...options,
    };
    const opts = targetForm._inventoryPackOptions;
    for (const name of ["units_per_pack", "pack_count", "loose_units"]) {
      const field = targetForm.querySelector(`[name="${name}"]`);
      if (field) {
        field.addEventListener("input", () => updatePackCounter(targetForm));
        field.addEventListener("change", () => updatePackCounter(targetForm));
      }
    }
    targetForm.querySelectorAll(".pack-mode-btn[data-entry-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextMode = btn.dataset.entryMode;
        setPackEntryMode(targetForm, nextMode, {
          clearPackSize: nextMode === "units" && Boolean(targetForm.querySelector("[name=clear_units_per_pack]")),
          preserveTotal: true,
        });
        if (nextMode === "packs") {
          const sizeField = targetForm.querySelector("[name=units_per_pack]");
          const packField = targetForm.querySelector("[name=pack_count]");
          if (
            sizeField &&
            !sizeField.disabled &&
            !sizeField.readOnly &&
            (!sizeField.value || Number(sizeField.value) < 2 || Number(sizeField.value) > opts.maxUnitsPerPack)
          ) {
            sizeField.focus();
          } else if (packField) {
            packField.focus();
            packField.select?.();
          }
        } else {
          focusCountInput(targetForm);
        }
      });
    });
    updatePackCounter(targetForm);
  }

  function configurePackCounter(targetForm, productData = null, existingEntry = null, options = {}) {
    const opts = getPackOptions(targetForm, options);
    const box = targetForm.querySelector("[data-pack-counter]");
    const units = targetForm.querySelector("[name=units_per_pack]");
    const packCount = targetForm.querySelector("[name=pack_count]");
    const loose = targetForm.querySelector("[name=loose_units]");
    const equivalent = targetForm.querySelector("[data-pack-equivalent]");
    if (!box || !units || !packCount || !loose) return;

    box.hidden = false;
    const rawProductSize = productData ? Number(productData.units_per_pack || 0) : Number(units.value || 0);
    const rawSnapshot =
      existingEntry && existingEntry.units_per_pack_snapshot
        ? Number(existingEntry.units_per_pack_snapshot)
        : 0;
    const hasCorruptedSize = rawProductSize > opts.maxUnitsPerPack || rawSnapshot > opts.maxUnitsPerPack;

    if (hasCorruptedSize) {
      units.value = "";
      packCount.value = "0";
      loose.value = existingEntry ? existingEntry.quantity ?? existingEntry.good_quantity ?? 0 : 0;
      setPackEntryMode(targetForm, "units", { clearPackSize: true });
      if (equivalent) {
        equivalent.hidden = false;
        equivalent.textContent =
          "Previous pack size looked like a barcode scan and was cleared. Enter the quantity in single units and save.";
      }
      return;
    }

    const configured = rawProductSize;
    if (productData) units.value = configured || "";
    if (existingEntry && existingEntry.count_entry_mode === "packs" && rawSnapshot >= 2) {
      units.value = rawSnapshot;
      packCount.value = existingEntry.pack_count_entered ?? 0;
      loose.value = existingEntry.loose_units_entered ?? 0;
      setPackEntryMode(targetForm, "packs");
    } else if (configured >= 2 && !(existingEntry && existingEntry.count_entry_mode === "units")) {
      if (existingEntry) {
        const qty = Number(existingEntry.quantity ?? existingEntry.good_quantity ?? 0);
        packCount.value = Math.floor(qty / configured);
        loose.value = qty % configured;
      } else {
        packCount.value = 0;
        loose.value = 0;
      }
      setPackEntryMode(targetForm, "packs");
    } else {
      packCount.value = 0;
      loose.value = existingEntry ? existingEntry.quantity ?? existingEntry.good_quantity ?? 0 : 0;
      setPackEntryMode(targetForm, "units", { clearPackSize: false });
    }

    if (equivalent) {
      if (existingEntry) {
        equivalent.hidden = false;
        equivalent.textContent =
          existingEntry.count_entry_mode === "packs"
            ? "Previously entered as packs and loose units."
            : "Previous entry was saved as total units.";
      } else {
        equivalent.hidden = true;
        equivalent.textContent = "";
      }
    }
  }

  function bindCameraScanner({
    video,
    cameraWrap,
    startButton,
    stopButton,
    photoInput,
    onCode,
    toast = defaultToast,
    getCurrentCode = () => "",
  }) {
    if (!video || !cameraWrap || !startButton || !stopButton) return { close: () => {} };
    let stream = null;
    let detector = null;
    let scanning = false;
    let scanLock = false;
    let lastCode = "";

    const close = () => {
      scanning = false;
      if (stream) stream.getTracks().forEach((track) => track.stop());
      stream = null;
      video.srcObject = null;
      startButton.disabled = false;
      stopButton.disabled = true;
      cameraWrap.hidden = true;
    };

    const acceptCode = async (code) => {
      const clean = String(code || "").trim();
      if (!clean) return;
      if (scanLock || (clean === lastCode && getCurrentCode() === clean)) return;
      scanLock = true;
      lastCode = clean;
      close();
      toast("Barcode detected. Camera closed so you can finish the entry.", "success");
      if (navigator.vibrate) navigator.vibrate(80);
      try {
        if (typeof onCode === "function") await onCode(clean);
      } finally {
        setTimeout(() => {
          scanLock = false;
        }, 500);
      }
    };

    const loop = async () => {
      if (!scanning || !detector) return;
      try {
        const codes = await detector.detect(video);
        if (codes.length) await acceptCode(codes[0].rawValue);
      } catch (_) {}
      if (scanning) requestAnimationFrame(loop);
    };

    startButton.addEventListener("click", async () => {
      if (!window.isSecureContext) {
        toast("Live camera scanning requires HTTPS. This local IP connection can still use manual or Bluetooth scanner entry.", "error");
        return;
      }
      if (!("BarcodeDetector" in window)) {
        toast("This browser version does not provide BarcodeDetector. Use photo or manual entry.", "error");
        return;
      }
      try {
        detector = new BarcodeDetector({
          formats: ["ean_13", "ean_8", "upc_a", "upc_e", "code_128", "code_39", "qr_code"],
        });
        cameraWrap.hidden = false;
        stream = await navigator.mediaDevices.getUserMedia({
          video: { facingMode: { ideal: "environment" }, width: { ideal: 1280 }, height: { ideal: 720 } },
          audio: false,
        });
        video.srcObject = stream;
        await video.play();
        scanning = true;
        startButton.disabled = true;
        stopButton.disabled = false;
        loop();
      } catch (_) {
        cameraWrap.hidden = true;
        toast("Camera permission was denied or no camera is available.", "error");
      }
    });

    stopButton.addEventListener("click", close);

    if (photoInput) {
      photoInput.addEventListener("change", async (event) => {
        if (!("BarcodeDetector" in window)) {
          toast("Photo decoding is not supported in this browser.", "error");
          return;
        }
        const file = event.target.files?.[0];
        if (!file) return;
        try {
          detector = detector || new BarcodeDetector();
          const bitmap = await createImageBitmap(file);
          const codes = await detector.detect(bitmap);
          bitmap.close();
          if (codes.length) acceptCode(codes[0].rawValue);
          else toast("No barcode found in that photo. Move closer and retry.", "error");
        } catch (_) {
          toast("Could not read that image.", "error");
        } finally {
          photoInput.value = "";
        }
      });
    }

    window.addEventListener("beforeunload", () => {
      if (stream) stream.getTracks().forEach((track) => track.stop());
    });

    return { close };
  }

  function autofillSuggestedProduct(input, product, { onAutofill, toast = defaultToast } = {}) {
    if (!product || input.dataset.suggestAutofill !== "product-details") return;
    const target = input.closest("form");
    if (!target) return;

    const fill = (name, value) => {
      const targetField = target.querySelector(`[name="${name}"]`);
      if (!targetField || targetField.disabled || value === undefined || value === null) return false;
      if (targetField.tagName === "SELECT") {
        const wanted = String(value).trim().toLowerCase();
        if (!wanted) return false;
        const match = [...targetField.options].find(
          (opt) => opt.textContent.trim().toLowerCase() === wanted
        );
        if (match) {
          targetField.value = match.value;
          targetField.dispatchEvent(new Event("change", { bubbles: true }));
          return true;
        }
        return false;
      }
      targetField.value = value;
      targetField.dispatchEvent(new Event("input", { bubbles: true }));
      targetField.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    };

    fill("variant", product.variant || "");
    const categoryName = product.category || "";
    const categoryField = target.querySelector('[name="category"]');
    if (categoryField && categoryField.tagName === "SELECT") {
      if (!fill("category", categoryName) && categoryName) {
        fill("new_category", categoryName);
      }
    } else {
      fill("category", categoryName);
    }
    const sellingPrice = product.selling_price ?? product.price;
    if (sellingPrice !== undefined && sellingPrice !== null && sellingPrice !== "") {
      fill("selling_price", sellingPrice);
    }
    if (Object.prototype.hasOwnProperty.call(product, "cost_price")) {
      fill("cost_price", product.cost_price);
    }
    if (product.reorder_level !== undefined && product.reorder_level !== null) {
      fill("reorder_level", product.reorder_level);
    }
    fill("units_per_pack", product.units_per_pack ?? "");
    fill("pack_selling_price", product.pack_selling_price ?? "");
    target.dataset.autofilledProductId = String(product.id || "");
    if (typeof onAutofill === "function") onAutofill(product, target);
    toast("Related product details filled automatically. Review and edit what is different.", "success");
  }

  function enhanceSuggestionInputs(root = document) {
    root.querySelectorAll("[data-suggest-field]").forEach((input) => {
      const existingWrap = input.closest(".suggest-wrap");
      if (existingWrap && existingWrap.querySelector("[data-suggest-menu]")) return;
      const field = input.dataset.suggestField || "item";
      const wrap = document.createElement("div");
      wrap.className = "suggest-wrap";
      input.parentNode.insertBefore(wrap, input);
      wrap.appendChild(input);
      const menu = document.createElement("div");
      menu.className = "suggest-menu";
      menu.dataset.suggestMenu = field;
      menu.hidden = true;
      wrap.appendChild(menu);
    });
  }

  function bindSuggestions(input, { url, onAutofill, toast = defaultToast } = {}) {
    if (!input || !url) return;
    const field = input.dataset.suggestField;
    const wrap = input.closest(".suggest-wrap");
    const menu = wrap ? wrap.querySelector("[data-suggest-menu]") : null;
    if (!menu) return;

    let timer = null;
    let controller = null;
    const hide = () => {
      menu.hidden = true;
      menu.replaceChildren();
    };
    const render = (items) => {
      menu.replaceChildren();
      if (!items.length) {
        hide();
        return;
      }
      items.slice(0, 8).forEach((item) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "suggest-option";
        const strong = document.createElement("strong");
        strong.textContent = item.value;
        button.appendChild(strong);
        if (item.meta) {
          const small = document.createElement("small");
          small.textContent = item.meta;
          button.appendChild(small);
        }
        button.addEventListener("mousedown", (event) => event.preventDefault());
        button.addEventListener("click", () => {
          input.value = item.value;
          input.dispatchEvent(new Event("change", { bubbles: true }));
          if (field === "name") autofillSuggestedProduct(input, item.product, { onAutofill, toast });
          hide();
          input.focus();
        });
        menu.appendChild(button);
      });
      menu.hidden = false;
    };

    input.addEventListener("input", () => {
      clearTimeout(timer);
      const q = input.value.trim();
      if (q.length < 2) {
        if (controller) controller.abort();
        hide();
        return;
      }
      timer = setTimeout(async () => {
        if (controller) controller.abort();
        controller = new AbortController();
        try {
          const response = await fetch(`${url}?q=${encodeURIComponent(q)}`, {
            headers: { "X-Requested-With": "XMLHttpRequest" },
            signal: controller.signal,
          });
          if (!response.ok) {
            hide();
            return;
          }
          const data = await response.json();
          const seen = new Set();
          const items = [];
          for (const product of data.results || []) {
            let value = "";
            let meta = "";
            if (field === "name") {
              value = product.name || "";
              meta = [product.variant, product.category].filter(Boolean).join(" · ");
            } else if (field === "variant") {
              value = product.variant || "";
              meta = product.name || "";
            } else if (field === "category") {
              value = product.category || "";
              meta = product.name || "";
            }
            const key = value.trim().toLowerCase();
            if (!key || seen.has(key) || !key.includes(q.toLowerCase())) continue;
            seen.add(key);
            items.push({ value, meta, product });
          }
          render(items);
        } catch (err) {
          if (err.name !== "AbortError") hide();
        }
      }, 120);
    });

    input.addEventListener("focus", () => {
      if (input.value.trim().length >= 2) input.dispatchEvent(new Event("input"));
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "Escape") hide();
    });
    document.addEventListener("click", (event) => {
      if (!menu.contains(event.target) && event.target !== input) hide();
    });
  }

  window.InventoryEntry = {
    bindPackCounter,
    setPackEntryMode,
    updatePackCounter,
    configurePackCounter,
    validatePackCounter,
    bindCameraScanner,
    enhanceSuggestionInputs,
    bindSuggestions,
    autofillSuggestedProduct,
  };
})();
