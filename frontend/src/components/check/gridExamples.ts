// High voltage is positive. Illustrative AC runs only. 4 feeders, 80 houses, 250 kVA, 20 seeds × 21 test days.
// Same-quarter S (kVA) grouped by trailing-week level. lo/hi are deciles.
// These are simulated distributions. Never use them as a local transformer estimate.
interface Example { index: number; n: number; over: number; buy: number; lo: number; median: number; hi: number }
export const examples: Record<'distributed' | 'remote' | 'raised', Example[]> = {
  distributed: [
    { index: -2, n: 758, over: 341, buy: 341, lo: 174.3, median: 243.6, hi: 300.0 },
    { index: -1, n: 1480, over: 192, buy: 192, lo: 131.0, median: 187.6, hi: 257.7 },
    { index: 0, n: 35762, over: 237, buy: 28, lo: 31.0, median: 69.6, hi: 156.6 },
    { index: 1, n: 1508, over: 480, buy: 0, lo: 133.5, median: 224.3, hi: 303.8 },
    { index: 2, n: 812, over: 454, buy: 0, lo: 180.1, median: 259.9, hi: 331.8 },
  ],
  remote: [
    { index: -2, n: 695, over: 257, buy: 257, lo: 156.4, median: 217.9, hi: 299.9 },
    { index: -1, n: 1496, over: 209, buy: 209, lo: 123.0, median: 178.1, hi: 262.0 },
    { index: 0, n: 35809, over: 305, buy: 96, lo: 31.0, median: 69.6, hi: 158.9 },
    { index: 1, n: 1510, over: 480, buy: 0, lo: 133.5, median: 224.3, hi: 303.7 },
    { index: 2, n: 810, over: 454, buy: 0, lo: 180.0, median: 260.4, hi: 331.9 },
  ],
  raised: [
    { index: -2, n: 515, over: 237, buy: 237, lo: 177.5, median: 242.6, hi: 300.5 },
    { index: -1, n: 1094, over: 180, buy: 180, lo: 133.1, median: 190.5, hi: 265.9 },
    { index: 0, n: 34478, over: 296, buy: 142, lo: 31.3, median: 70.0, hi: 159.8 },
    { index: 1, n: 2341, over: 402, buy: 0, lo: 41.9, median: 160.5, hi: 273.8 },
    { index: 2, n: 1892, over: 588, buy: 0, lo: 51.1, median: 206.3, hi: 312.3 },
  ],
}
