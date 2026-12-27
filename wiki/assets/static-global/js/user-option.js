/**
 * Build one row of a user autocomplete dropdown.
 *
 * Shared by mention-dropdown.js and username-autocomplete.js.
 *
 * SECURITY: people choose their own display names, so they're set as text,
 * never parsed as HTML.
 */
function createUserOption(user) {
  var el = document.createElement('div');
  el.className = 'px-3 py-2 hover:bg-gray-100 dark:hover:bg-gray-700 cursor-pointer text-sm flex items-center gap-2';
  if (user.gravatar_url) {
    var img = document.createElement('img');
    img.src = user.gravatar_url;
    img.className = 'w-5 h-5 rounded-full';
    img.alt = '';
    el.appendChild(img);
  }
  var name = document.createElement('span');
  name.textContent = user.display_name;
  el.appendChild(name);
  var handle = document.createElement('span');
  handle.className = 'text-gray-400 text-xs';
  handle.textContent = '@' + user.username;
  el.appendChild(handle);
  return el;
}
