/** Display-only analysis of a fixed seven-day recorder response. */
import { isNumber } from '@/utils/format'
import type { seriesForWeek, Values } from './gridWeek'

const STEP = 900_000
const DAY = 96
const WEEK = 7 * DAY
const TRAIN = WEEK * 2 / 3

/** A discontinuity splits the series. Only whole 24-hour periods enter the DFT. */
export function spectrum(values: Values, times: readonly number[]) {
  let run = 0, n = 0, end = 0
  for (let i = 0; i < values.length; i++) {
    if (!isNumber(values[i]) || !isNumber(times[i])) { run = 0; continue }
    run = run && times[i]! - times[i-1]! === STEP ? run + 1 : 1
    const length = Math.floor(run / DAY) * DAY
    if (length >= n) { n = length; end = i + 1 }
  }
  // With fewer than three days the neighbouring 24 and 12 h bands would overlap.
  if (n < 3*DAY || n > WEEK) return null
  const days = n / DAY
  const start = end - n
  const x = values.slice(start, end).map(v => v! - values[start]!)
  const mid = (n-1)/2
  const slope = x.reduce((s,v,i) => s + v*(i-mid),0) * 12 / (n*(n*n-1))
  const cos = x.map((_,i) => Math.cos(2*Math.PI*i/n))
  const sin = x.map((_,i) => Math.sin(2*Math.PI*i/n))
  const window = cos.map(c => (1-c)/2)
  const detrended = x.map((v,i) => v - slope*i)
  const center = 2*detrended.reduce((s,v,i) => s + v*window[i]!,0)/n
  const z = detrended.map((v,i) => (v-center)*window[i]!)
  const total = n*z.reduce((s,v) => s+v*v,0)
  if (!Number.isFinite(total) || total < n*n*1e-20) return null

  // Parseval, one-sided energy shares. Look up roots of unity once per input sample.
  const bins = [0]
  let best = 1
  for (let k=1; k<=n/2; k++) {
    let re = 0, im = 0
    for (let i=0; i<n; i++) {
      const j = (k*i) % n
      re += z[i]! * cos[j]!
      im -= z[i]! * sin[j]!
    }
    bins.push((k === n/2 ? 1 : 2)*(re*re + im*im)/total)
    if (bins[k]! > bins[best]!) best = k
  }
  const bands = [days, 2*days, 3*days].map(k => bins[k-1]! + bins[k]! + bins[k+1]!)
  return { bins, bands, n, start:times[start]!, end:times[end-1]! + STEP,
    period:24*days/best, peak:bins[best]! }
}

type Triple = [number, number, number]
type Matrix = [Triple, Triple, Triple]
const axes = [0,1,2] as const
const dot = (a: Triple, b: Triple) => a[0]*b[0]+a[1]*b[1]+a[2]*b[2]
const trace = (m: Matrix) => m[0][0]+m[1][1]+m[2][2]

function scatter(rows: Triple[], origin?: Triple): Matrix {
  const sums: Triple = [0,0,0]
  if (!origin) for (const x of rows) for (const j of axes) sums[j] += x[j]/rows.length
  const mu = origin ?? sums
  const m: Matrix = [[0,0,0],[0,0,0],[0,0,0]]
  for (const x of rows) for (const i of axes) for (const j of axes) m[i][j] += (x[i]-mu[i])*(x[j]-mu[j])
  return m
}

/** Symmetric 3x3 Jacobi diagonalisation. The principal axis can be perpendicular to the mean. */
function principal(input: Matrix) {
  const a: Matrix = [[...input[0]],[...input[1]],[...input[2]]]
  const basis: Matrix = [[1,0,0],[0,1,0],[0,0,1]]
  const total = trace(a)
  for (let sweep=0; sweep<10; sweep++) {
    for (const [i,j] of [[0,1],[0,2],[1,2]] as const) {
      if (Math.abs(a[i][j]) < 1e-13*total) continue
      const angle = Math.atan2(2*a[i][j],a[i][i]-a[j][j])/2
      const c = Math.cos(angle), s = Math.sin(angle)
      const rotate = (x:number,y:number): [number,number] => [c*x+s*y,c*y-s*x]
      for (const k of axes) [a[i][k],a[j][k]] = rotate(a[i][k],a[j][k])
      for (const k of axes) [a[k][i],a[k][j]] = rotate(a[k][i],a[k][j])
      for (const k of axes) [basis[i][k],basis[j][k]] = rotate(basis[i][k],basis[j][k])
    }
  }
  const [first, second] = [...axes].sort((i,j) => a[j][j]-a[i][i])
  const top = a[first!][first!]
  const tied = top-a[second!][second!] <= total*1e-10
  return { pc: top/total, axis:tied ? null : basis[first!] }
}

function projection(m: Matrix, v: Triple) {
  return Math.min(1,Math.max(0,
    (v[0]*dot(m[0],v)+v[1]*dot(m[1],v)+v[2]*dot(m[2],v))/(trace(m)*dot(v,v))))
}

const equal: Triple = [1,1,1]
const variable = (m:Matrix) => Number.isFinite(trace(m)) && trace(m)>1e-12
function full(rows: Triple[]) {
  const m = scatter(rows)
  if (!variable(m)) return null
  return { common:projection(m,equal), pc:principal(m).pc }
}

function heldOut(learn: Triple[], test: Triple[]) {
  if (learn.length < 3 || test.length < 3) return null
  const center: Triple = [0,0,0]
  for (const x of learn) for (const i of axes) center[i] += x[i]/learn.length
  const fit = scatter(learn,center)
  const later = scatter(test,center)
  if (!variable(fit) || !variable(later)) return null
  const axis = principal(fit).axis
  return axis && { common:projection(later,equal), pc:projection(later,axis) }
}

export function phaseComparison(data: ReturnType<typeof seriesForWeek>) {
  const {times, phases, raw, clean} = data
  if (times.length !== WEEK || times.some((t,i) => t !== times[0]! + i*STEP)) return null
  const measured: Triple[] = [], learn: Triple[] = [], test: Triple[] = []
  phases.forEach((v,i) => {
    const mean = raw[i], corrected = clean[i]
    if (v?.length!==3 || !isNumber(mean) || !isNumber(corrected)) return
    // Reuse the applied adjustment. No second fit or per-phase estimate.
    const delta = corrected-mean
    measured.push([v[0]!,v[1]!,v[2]!])
    const target = i < TRAIN ? learn : test
    target.push([v[0]!+delta,v[1]!+delta,v[2]!+delta])
  })
  if (measured.length < 3) return null
  const before = full(measured), after = full([...learn,...test])
  if (!before || !after) return null
  return { raw:before, clean:after, test:heldOut(learn,test), split:times[TRAIN]!,
    learnN:learn.length, testN:test.length }
}
