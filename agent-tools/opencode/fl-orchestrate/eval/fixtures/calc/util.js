export function add(a, b) {
  return a + b;
}

export function subtract(a, b) {
  return a - b;
}

// Mean of a list of numbers.
export function average(list) {
  return list.reduce((sum, x) => sum + x, 0) / list.length;
}
