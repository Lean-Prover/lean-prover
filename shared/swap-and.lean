namespace Logic

variable (P Q : Prop)

theorem swap_and (h : P ∧ Q) : Q ∧ P := by
  constructor
  · exact h.right
  · exact h.left

end Logic
