async function submitLegacyCard(stripe, card) {
  const result = await stripe.createToken(card);
  return result.token ? "tok_card_demo" : null;
}
