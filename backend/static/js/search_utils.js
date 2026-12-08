/* search_utils.js · Sistema Invagro
 * Búsqueda tolerante: sin importar tildes, mayúsculas, orden de
 * las palabras ni guiones en teléfonos/RTN.
 *   InvagroSearch.matches("José Martínez 0801-1988", "martinez jose") -> true
 */
(function () {
  if (window.InvagroSearch) return;

  function normalize(value) {
    return String(value || "")
      .normalize("NFD")
      .replace(/[̀-ͯ]/g, "")
      .toLowerCase()
      .replace(/\s+/g, " ")
      .trim();
  }

  function digits(value) {
    return String(value || "").replace(/\D/g, "");
  }

  function matches(text, query) {
    var q = normalize(query);
    if (!q) return true;
    var haystack = normalize(text);
    var haystackDigits = digits(text);
    return q.split(" ").every(function (word) {
      if (!word) return true;
      if (haystack.indexOf(word) !== -1) return true;
      var d = digits(word);
      return d.length >= 3 && d.length === word.replace(/[\s-]/g, "").length && haystackDigits.indexOf(d) !== -1;
    });
  }

  window.InvagroSearch = { normalize: normalize, digits: digits, matches: matches };
})();
