// `hq/restyled-primitive`: a primitive is styled in the sheets that draw it,
// never restyled for one page by a selector that names it beside the page's
// class.

import stylelint from "stylelint";

const {
  createPlugin,
  utils: { report, ruleMessages, validateOptions },
} = stylelint;

const ruleName = "hq/restyled-primitive";

const messages = ruleMessages(ruleName, {
  rejected: (selector, primitive, sheets) =>
    `"${selector}" restyles the ${primitive} primitive from a page's class: grow it in ${sheets} (a variant its Part declares) and draw the page with it`,
});

// What a selector names inside `:not()` is what the element is not.
const notInside = String.raw`(?<!:not\((?:[^()]|\([^()]*\))*)`;
const classes = (names) => String.raw`\.(?:${names})(?![-\w])`;

const inKeyframes = (rule) => {
  for (let node = rule.parent; node; node = node.parent) {
    if (node.type === "atrule" && /keyframes$/i.test(node.name)) return true;
  }
  return false;
};

const rule = (primary) => (root, result) => {
  const valid = validateOptions(result, ruleName, {
    actual: primary,
    possible: {
      primitives: [(each) => typeof each?.name === "string" && typeof each?.classes === "string" && Array.isArray(each?.sheets) && (each.parts === undefined || Array.isArray(each.parts))],
      sheet: [(value) => typeof value === "string"],
    },
  });
  if (!valid) return;
  const { primitives, sheet = "" } = primary;
  // Any class but a primitive's own, a part one declares, and a state
  // (`is-*`, `has-*`) is a page's.
  const vocabulary = [
    ...primitives.flatMap((each) => [each.classes, ...(each.parts ?? [])]),
    String.raw`is-[\w-]+`,
    String.raw`has-[\w-]+`,
  ].join("|");
  const pageClass = String.raw`${notInside}\.(?!(?:${vocabulary})(?![-\w]))[a-zA-Z_][\w-]*`;
  const checked = primitives
    .filter((each) => !each.sheets.includes(sheet))
    .map((each) => ({
      ...each,
      pattern: new RegExp(String.raw`^(?=[\s\S]*${notInside}${each.names ?? classes(each.classes)})[\s\S]*${pageClass}`),
    }));
  root.walkRules((owner) => {
    if (inKeyframes(owner)) return;
    owner.selectors.forEach((word) => {
      const primitive = checked.find((each) => each.pattern.test(word));
      if (!primitive) return;
      const sheets = primitive.sheets.map((each) => `${each}.css`).join(" or ");
      report({ message: messages.rejected, messageArgs: [word, primitive.name, sheets], node: owner, word, result, ruleName });
    });
  });
};

rule.ruleName = ruleName;
rule.messages = messages;

export default createPlugin(ruleName, rule);
