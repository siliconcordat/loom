# Test criteria

K1 passes if all compiled entries have zero local memory and spill bytes, the count kernel has five LOP3 instructions, and every CPU and GPU comparison agrees. Test every truth table, a packed sweep of all nibbles and random words, then check every hidden layer and the ten scores.

K2 compares the five instructions with an ordinary adder, byte sums and half precision sums. Since there was no speed cutoff, call a sweep a pass only if the five instructions have lower median event time than each comparator at every size. Show every ratio.

K3 compares median elapsed time for a single synchronised batch of 1,024 images from device input to ten scores and argmax. All paths use CUDA graphs. Both one and two gates must beat FP32 and the conversion path. Two gates must also beat the three gate implementation of K4. Report FP16 and a second three gate control that repeats the two gate truth table separately.

K4 requires results for all three seeds at equal feature counts and equal instruction budgets plus the predicted split on the 16 input states. No accuracy cutoff was specified. Report paired changes without declaring a required accuracy win.
