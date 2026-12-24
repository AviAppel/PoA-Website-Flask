// Approve / Deny buttons in the pending changes tables, without leaving the page.
//
// Every clicked button shows a spinner straight away, but requests go to the
// server one at a time: an approval can take several seconds, and the site only
// has a few workers, so sending them all at once could stall it for everyone.
// Without this script the buttons still work as ordinary form submits.
(function () {
  if (window.__changeActionsInit) return;
  window.__changeActionsInit = true;

  var LABELS = { Approved: 'Approved', Rejected: 'Denied' };
  var UNCONFIRMED = "The site didn't confirm this. Click again to check or retry.";
  var queue = [];
  var sending = false;

  // Fields and buttons are locked with a class, not `disabled`, because
  // Firefox restores `disabled` when the page is refreshed.
  function setBusy(job, busy) {
    job.row.classList.toggle('change-busy', busy);
    job.button.classList.toggle('btn-loading', busy);
    job.button.setAttribute('aria-busy', busy ? 'true' : 'false');
  }

  function showNote(job, className, role, text) {
    var note = document.createElement('div');
    note.className = className;
    note.setAttribute('role', role);
    note.textContent = text;
    job.cell.appendChild(note);
  }

  function finish(job, reply) {
    setBusy(job, false);
    var done = reply.status && reply.status !== 'Pending';
    if (done) {
      job.row.classList.add('change-done');
      job.cell.querySelectorAll('.btn').forEach(function (button) { button.remove(); });
      showNote(job, 'change-result change-result-' + reply.status.toLowerCase(), 'status',
        LABELS[reply.status] || reply.status);
    }
    if (reply.message) {
      showNote(job, done ? 'change-note' : 'change-error', done ? 'status' : 'alert', reply.message);
    }
  }

  function sendNext() {
    if (sending || !queue.length) return;
    sending = true;
    var job = queue[0];
    fetch(job.url, {
      method: 'POST',
      body: job.data,
      credentials: 'same-origin',
      headers: { 'X-Requested-With': 'fetch', 'Accept': 'application/json' }
    }).then(function (response) {
      if (response.redirected) {
        return { message: 'You may have been logged out. Refresh the page and try again.' };
      }
      return response.json();
    }).catch(function () {
      return { message: UNCONFIRMED };
    }).then(function (reply) {
      finish(job, reply);
    }).finally(function () {
      queue.shift();
      sending = false;
      sendNext();
    });
  }

  document.addEventListener('submit', function (event) {
    var form = event.target;
    var button = event.submitter;
    if (!button || !/^change-form-/.test(form.id)) return;
    event.preventDefault();

    var row = button.closest('tr');
    if (row.classList.contains('change-busy') || row.classList.contains('change-done')) return;

    var job = {
      row: row,
      button: button,
      cell: button.closest('td'),
      url: button.formAction,
      data: new URLSearchParams(new FormData(form))  // the ticks as they are now
    };
    job.cell.querySelectorAll('.change-error').forEach(function (note) { note.remove(); });
    setBusy(job, true);
    queue.push(job);
    sendNext();
  });

  window.addEventListener('beforeunload', function (event) {
    if (!queue.length) return;
    event.preventDefault();
    event.returnValue = '';
  });
})();
