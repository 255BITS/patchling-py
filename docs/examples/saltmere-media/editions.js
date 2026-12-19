// Source values mirror the four practice patches in patchling-saltmere/mini/examples.
// Recompute totals and the referee's score here so a visitor can compare any matchup.
const formations = ['Shield Line', 'Fire Arrows', 'Outriders'];
const traits = ['guard', 'range', 'speed'];
const routes = [[0, 0, 0, 1], [1, 1, 1, 2], [2, 2, 2, 0]];
const initial = [[4, 2, 2], [3, 3, 2], [4, 1, 3]];
const first = [initial[0], [2, 4, 2], initial[2]];

const editions = [
  {
    patch: 'start', stats: initial,
    note: 'Every formation can take Bell Bridge. None can take Twin Mills. Try giving Fire Arrows more range.',
  },
  {
    patch: 'tune-1', stats: first,
    note: 'Fire Arrows trades one guard for one range. It wins at the mills but gives up the bridge. Can we give Shield Line a route of its own?',
  },
  {
    patch: 'tune-2', stats: [first[0], first[1], [2, 2, 4]],
    note: 'The Outriders trade two guard for range and speed. Each route now has one winner. The riders can still score eight at the bridge.',
  },
  {
    patch: 'sprint', stats: [first[0], first[1], [1, 1, 6]],
    note: 'A different last brief asks for the widest winning margin. The Outriders score 19 at the abbey but only four at the bridge. Which ending would you keep?',
  },
];

const lab = document.querySelector('#edition-lab');
const versions = [...lab.querySelectorAll('.edition-picker button')];
const names = [...lab.querySelectorAll('thead th')].slice(1).map(th => th.textContent);
const cells = [];
let version = 0;
let selected;

function matchPoints(stats, row, column) {
  return routes[column].reduce((sum, trait) => sum + stats[row][trait], 0);
}

function showMatch() {
  // Start with the changed route. Keep a visitor's explicit selection across editions.
  const [row, column] = selected ?? (version < 2 ? [1, 1] : [2, 2]);
  const stats = editions[version].stats[row];
  const turns = routes[column];
  const points = turns.map(trait => stats[trait]);
  const total = points.reduce((a, b) => a + b, 0);
  for (const cell of cells) {
    cell.button.setAttribute('aria-pressed', String(cell.row === row && cell.column === column));
  }
  lab.querySelector('#match-title').textContent = formations[row] + ' at ' + names[column];
  lab.querySelector('#match-total').textContent =
    `3 × ${traits[turns[0]]} (${points[0]}) + ${traits[turns[3]]} (${points[3]}) = ${total} · ${total >= 12 ? 'Win' : 'Loss'}`;
  // Use the same formation, route and scale for all four editions, including both endings.
  lab.querySelector('#match-history').replaceChildren(...editions.map(({stats}, i) => {
    const result = matchPoints(stats, row, column);
    const entry = document.createElement('div');
    const title = document.createElement('span');
    title.textContent = versions[i].textContent;
    const value = document.createElement('strong');
    value.textContent = result + (result >= 12 ? ' Win' : ' Loss');
    entry.append(title, value);
    entry.classList.toggle('victory', result >= 12);
    entry.style.setProperty('--points', result);
    return entry;
  }));
}

function showEdition(index) {
  version = index;
  const {stats, note, patch} = editions[index];
  versions.forEach((button, i) => button.setAttribute('aria-pressed', String(i === index)));
  const winners = routes.map(() => []);
  for (const {button, row, column} of cells) {
    const total = matchPoints(stats, row, column);
    const won = total >= 12;
    if (won) winners[column].push(row);
    button.classList.toggle('victory', won);
    button.textContent = (won ? '✓ ' : '') + total;
    button.setAttribute('aria-label',
      `${total} points, ${formations[row]} at ${names[column]}, ${won ? 'win' : 'loss'}`);
  }
  const score = new Set(winners.filter(group => group.length === 1).flat()).size;
  lab.querySelector('#edition-score').textContent = score + '/3';
  lab.querySelector('#edition-report').textContent = note;
  const link = lab.querySelector('#edition-diff');
  link.href = 'https://github.com/255BITS/patchling-saltmere/blob/main/mini/examples/' + patch + '.patch';
  link.textContent = 'Read ' + patch + '.patch ↗';
  showMatch();
}

const body = lab.querySelector('tbody');
formations.forEach((name, row) => {
  const tr = body.insertRow();
  const th = document.createElement('th');
  th.scope = 'row';
  th.textContent = name;
  tr.append(th);
  routes.forEach((_, column) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.addEventListener('click', () => {
      selected = [row, column];
      showMatch();
    });
    tr.insertCell().append(button);
    cells.push({button, row, column});
  });
});
versions.forEach((button, index) => button.addEventListener('click', () => showEdition(index)));
showEdition(0);
lab.hidden = false;
