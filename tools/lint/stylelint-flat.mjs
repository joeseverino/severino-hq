// `hq/flat`: no rule or at-rule is nested in a style rule. WebKit shares a
// parsed sheet across shadow roots only when it nests nothing
// (StyleSheetContents::isCacheable), so one nested rule makes every root on
// the component catalog parse each sheet again. Core's max-nesting-depth
// counts a rule in an `@media` in the sheet's `@layer` block as nested, and
// below an at-rule it ignores counts nothing, so it cannot say this.

import stylelint from "stylelint";

const {
  createPlugin,
  utils: { report, ruleMessages, validateOptions },
} = stylelint;

const ruleName = "hq/flat";
const messages = ruleMessages(ruleName, {
  rejected: (parent) => `Nested in "${parent}": write it as the whole selector it resolves to, after its parent`,
});

const rule = (primary) => (root, result) => {
  if (!validateOptions(result, ruleName, { actual: primary, possible: [true] })) return;
  root.walk((node) => {
    if ((node.type === "rule" || node.type === "atrule") && node.parent?.type === "rule") {
      report({ message: messages.rejected, messageArgs: [node.parent.selector], node, result, ruleName });
    }
  });
};

rule.ruleName = ruleName;
rule.messages = messages;

export default createPlugin(ruleName, rule);
