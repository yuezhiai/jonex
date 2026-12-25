// Incomplete fences consume the tail, so streamed code stays literal until it closes.
const backtickFence = /^ {0,3}(?<backticks>`{3,})[^\n]*(?:\n[\s\S]*?(?:^ {0,3}\k<backticks>`*[ \t]*(?=\n|$)|(?![\s\S]))|$)/;
const tildeFence = /^ {0,3}(?<tildes>~{3,})[^\n]*(?:\n[\s\S]*?(?:^ {0,3}\k<tildes>~*[ \t]*(?=\n|$)|(?![\s\S]))|$)/;
const inlineCode = /(?<!`)(?<ticks>`+)(?!`)[\s\S]*?(?<!`)\k<ticks>(?!`)/;
const mathToken = /(?<math>(?<!\\)(?:\\\[[\s\S]*?\\\]|\\\([^\n]*?\\\)|\$\$[\s\S]+?(?<!\\)\$\$|\$(?!\$)(?:\\[^\n]|[^$\\\n])+\$(?![A-Za-z0-9_$])|\\begin\{(?<environment>aligned|gathered|cases|[bBpPvV]?matrix)\}[\s\S]+?\\end\{\k<environment>\}))/;
// Formula and citation rewrites may touch displayed prose, but a link destination is an identifier.
const links = /!?\[(?:\\.|[^\]\n])*\]\((?:\\.|[^\n()]|\([^()\n]*\))*\)|<https?:\/\/[^<>\s]+>|(?:https?:\/\/|mailto:)[^\s<>]+/;
const MARKDOWN_TOKENS = new RegExp(
  [backtickFence, tildeFence, inlineCode, mathToken, links].map((pattern) => pattern.source).join('|'), 'gm',
);

export function mapMarkdown(content: string, prose: (text: string) => string, math = (text: string) => text,
  code = (text: string) => text) {
  let offset = 0;
  const pieces: string[] = [];
  for (const match of content.matchAll(MARKDOWN_TOKENS)) {
    pieces.push(prose(content.slice(offset, match.index)),
      match.groups?.math ? math(match[0]) : match.groups?.ticks ? code(match[0]) : match[0]);
    offset = match.index + match[0].length;
  }
  pieces.push(prose(content.slice(offset)));
  return pieces.join('');
}

const unit = '(?:kN·m|N/mm[²2]|kN|MPa|GPa|mm[²2]|mm|cm|kg|m)';
const letter = '[A-Za-zα-ωΑ-Ωϕϵϑ∑]';
const subscript = '(?:_(?:\\{[A-Za-z0-9+,-]+\\}|[A-Za-z0-9]+)|[₀-₉]+)';
const superscript = '(?:\\^(?:\\{[A-Za-z0-9+,-]+\\}|[A-Za-z]|[+-]?\\d+)|[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+)';
const number = '(?:\\d{1,3}(?:[ ,\\u202f]\\d{3})+|\\d+)(?:\\.\\d+)?';
const scalar = `${number}${superscript}?(?:(?:[ \\t]*${unit}|[ \\t]+N)(?![A-Za-z0-9]))?`;
const symbol = `${letter}(?:${subscript}|\\d+)?${superscript}?`;
const functionName = '(?:min|max|sin|cos|tan|log|ln|exp)';
const atom = `(?:${scalar}|${symbol}|\\.{3}|…|⋯)`;
const operator = '[=≈≠≤≥<>±×÷+*/−·-]';

function expressionWith(factor: string) {
  const term = `(?:${factor})+`;
  return `[+−-]?${term}(?:[ \\t]*${operator}[ \\t]*${term})*`;
}
function groupWith(content: string) {
  return `(?:${functionName}[ \\t]*|√[ \\t]*)?\\([ \\t]*${content}(?:,[ \\t]*${content})*[ \\t]*\\)${superscript}?`;
}
// Two bounded group levels cover the calculations in course answers. Already-delimited
// LaTeX remains available for larger expressions and does not pass through this inference.
const group = groupWith(expressionWith(atom));
const nestedGroup = groupWith(expressionWith(`${atom}|${group}`));
const expression = expressionWith(`${atom}|${nestedGroup}`);
const inlineFormula = new RegExp(`^${expression}$`, 'u');
const formulaBoundary = '[\\wα-ωΑ-Ω₀-₉⁰¹²³⁴⁵⁶⁷⁸⁹∑./:@#`^√]';
const proseFormula = new RegExp(`(?<!${formulaBoundary})(${expression})(?!${formulaBoundary})`, 'gu');
const obviousOperation = /[=≈≠≤≥<>±×÷+]/u;
const scriptedSymbol = new RegExp(`^${letter}(?:${subscript}${superscript}?|${superscript})$`, 'u');
const fraction = new RegExp(`^${letter}(?:${subscript})?[ \\t]*/[ \\t]*\\d+(?:\\.\\d+)?$`, 'u');
const units = new RegExp(`(?<=[0-9⁰¹²³⁴⁵⁶⁷⁸⁹])(?:[ \\t]*(${unit})|[ \\t]+(N))(?![A-Za-z0-9])`, 'gu');
const functions = new RegExp(`\\b(${functionName})(?=\\s*\\()`, 'gu');
const indexes = new RegExp(`${subscript}|${superscript}`, 'gu');
const mathSymbols: Record<string, string> = {
  '≈': '\\approx', '≠': '\\ne', '≤': '\\le', '≥': '\\ge', '±': '\\pm', '×': '\\times',
  '÷': '\\div', '−': '-', '·': '\\cdot', 'α': '\\alpha', 'β': '\\beta', 'γ': '\\gamma',
  'δ': '\\delta', 'σ': '\\sigma', 'τ': '\\tau', 'φ': '\\varphi', 'π': '\\pi',
  'Σ': '\\sum', '∑': '\\sum', 'Δ': '\\Delta', '…': '\\cdots', '⋯': '\\cdots',
};
const superscriptDigits = '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻';
const ordinaryDigits = '0123456789+-';

function isFormula(text: string) {
  if (scriptedSymbol.test(text) || fraction.test(text) || /^[Σ∑][A-Za-z]$/u.test(text)) return true;
  return obviousOperation.test(text) && !/[A-Za-z]{3}/.test(
    text.replace(units, '').replace(indexes, '').replace(functions, ''),
  );
}

function formulaBody(text: string) {
  return text
    .replace(units, (_, long: string | undefined, short: string | undefined) =>
      '\\,\\mathrm{' + (long || short || '').replace(/(?:²|(?<=mm)2)/, '^{2}').replace('·', '\\cdot ') + '}')
    .replace(/([A-Za-zα-ωΑ-Ω])_(?!\{)([A-Za-z0-9]+)/gu, '$1_{$2}')
    .replace(/\b([A-Za-z])(\d+)\b/g, '$1_{$2}')
    .replace(/[₀-₉]+/gu, digits => '_{' + [...digits].map(c => c.codePointAt(0)! - 0x2080).join('') + '}')
    .replace(/[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+/gu, digits =>
      '^{' + [...digits].map(c => ordinaryDigits[superscriptDigits.indexOf(c)]).join('') + '}')
    .replace(/\^(?!\{)([A-Za-z]|[+-]?\d+)/gu, '^{$1}')
    .replace(/(\d)[ \u202f](?=\d{3}(?!\d))/gu, '$1\\,')
    .replace(/√[ \t]*\(([^()\n]*)\)/gu, (_match, inner: string) => '\\sqrt{' + inner + '}')
    .replace(functions, (_match, name: string) => '\\' + name + ' ')
    .replace(/\.{3}/gu, '…')
    .replace(/[≈≠≤≥±×÷−·αβγδστφπΣ∑Δ…⋯]/gu, value => mathSymbols[value] + ' ');
}

export function normalizeAnswerMath(content: string) {
  const format = (text: string) => '$' + formulaBody(text.trim()) + '$';
  return normalizeMathDelimiters(mapMarkdown(content, text =>
    text.replace(proseFormula, (raw) => isFormula(raw) ? format(raw) : raw), undefined, token => {
    const value = token.replace(/^`+|`+$/g, '').trim();
    return inlineFormula.test(value) && isFormula(value) ? format(value) : token;
  }));
}

export function normalizeMathDelimiters(content: string) {
  // An unpaired dollar before a number is a price, not a math delimiter.
  return mapMarkdown(content, (text) => text.replace(/(?<!\\)\$(?=\d)/g, '\\$'), (token) => {
    // TeX operators work as script arguments only when grouped. Compiled articles
    // use both forms of e.g. N_\min, while a standalone \min must stay an operator.
    const expression = token.replace(/(?<!\\)([_^]\s*)(\\(?:min|max)(?![A-Za-z]))/g, '$1{$2}');
    if (expression.startsWith('\\(')) return '$' + expression.slice(2, -2).trim() + '$';
    if (expression.startsWith('\\[')) return '\n\n$$\n' + expression.slice(2, -2).trim() + '\n$$\n\n';
    if (expression.startsWith('\\begin{')) return '\n\n$$\n' + expression + '\n$$\n\n';
    if (expression.startsWith('$$') && !expression.includes('\n')) {
      return '\n\n$$\n' + expression.slice(2, -2).trim() + '\n$$\n\n';
    }
    return expression;
  });
}
