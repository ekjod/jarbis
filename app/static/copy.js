/* Copy buttons: <button class="copy" data-copy="text to copy">label</button> */
document.addEventListener('click', function (e) {
  var b = e.target.closest ? e.target.closest('.copy') : null;
  if (!b) return;
  e.preventDefault();
  var text = b.getAttribute('data-copy') || '';
  function done() {
    if (!b.hasAttribute('data-label')) b.setAttribute('data-label', b.textContent);
    b.textContent = 'Copied';
    b.classList.add('copied');
    clearTimeout(b._t);
    b._t = setTimeout(function () {
      b.textContent = b.getAttribute('data-label');
      b.classList.remove('copied');
    }, 900);
  }
  function fallback() {
    var t = document.createElement('textarea');
    t.value = text;
    t.setAttribute('readonly', '');
    t.style.position = 'fixed';
    t.style.opacity = '0';
    document.body.appendChild(t);
    t.select();
    try { if (document.execCommand('copy')) done(); } catch (err) { /* nothing more to try */ }
    document.body.removeChild(t);
  }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done, fallback);
  } else {
    fallback();
  }
});
