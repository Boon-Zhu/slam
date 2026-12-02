# Both endpoints must exactly match entries in the same capability revision.
MotionTarget previous
MotionTarget following
# All old axes to clear before a new nonzero write, using AxisWrite bits.
uint8 clear_mask
