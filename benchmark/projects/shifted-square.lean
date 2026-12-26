import Mathlib.Analysis.InnerProductSpace.Basic
import Mathlib.Tactic.Linarith
import Mathlib.Tactic.Ring

variable {E : Type*} [NormedAddCommGroup E] [InnerProductSpace ℝ E]

theorem centeredPair (x y z : E) :
    ‖x + y - (z + z)‖ ^ 2 + ‖x - y‖ ^ 2 =
      2 * (dist x z ^ 2 + dist y z ^ 2) := by
  sorry

theorem positiveQuartic (x y : ℝ) :
    0 < x ^ 4 + 4 * x ^ 3 * y + 6 * x ^ 2 * y ^ 2 + 4 * x * y ^ 3 + y ^ 4 + 7 := by
  sorry
