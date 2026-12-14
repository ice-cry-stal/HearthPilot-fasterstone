using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;

internal interface ITurnValueModel
{
    double Predict(double[] features);
}

internal sealed record TurnValueModel(double[][] Hidden, double[] Output, double Bias) : ITurnValueModel
{
    private const int Width = 24;

    public static double[] Features(Controller player, int turn)
    {
        var own = new FairPlayer(player, true);
        var enemy = new FairPlayer(player.Opponent);
        // LearnedValue uses only the count of opponent hand cards.
        return LearnedValue.Features(own, enemy, turn, own.Hand)
            .Select(value => Math.Clamp(value / 4, -4, 4)).ToArray();
    }

    public double Predict(double[] features)
    {
        double logit = Bias;
        for (int unit = 0; unit < Hidden.Length; unit++)
            logit += Output[unit] * Activation(Hidden[unit], features);
        return Sigmoid(logit);
    }

    public static TurnValueModel Fit((double[] Features, double Outcome)[][] groups)
    {
        var rows = groups.SelectMany(group => group).ToArray();
        if (rows.Length == 0) throw new InvalidOperationException("No complete sampled outcomes.");
        var random = new Random(42);
        int dimensions = rows[0].Features.Length;
        var hidden = Enumerable.Range(0, Width)
            .Select(_ => Enumerable.Range(0, dimensions).Select(_ => (random.NextDouble() - .5) * .4).ToArray()).ToArray();
        var output = hidden.Select(_ => (random.NextDouble() - .5) * .3).ToArray();
        double bias = 0;
        var activations = new double[Width];
        int[] order = Enumerable.Range(0, groups.Length).ToArray();
        for (int epoch = 0; epoch < 120; epoch++)
        {
            random.Shuffle(order.AsSpan());
            double rate = .045 / (1 + .015 * epoch);
            foreach (int index in order)
            {
                var group = groups[index];
                foreach (var (features, target) in group)
                {
                    double logit = bias;
                    for (int unit = 0; unit < Width; unit++)
                    {
                        activations[unit] = Activation(hidden[unit], features);
                        logit += output[unit] * activations[unit];
                    }
                    double delta = rate * (Sigmoid(logit) - target) / group.Length;
                    bias -= delta;
                    for (int unit = 0; unit < Width; unit++)
                    {
                        double a = activations[unit];
                        double gradient = delta * output[unit] * (1 - a * a);
                        output[unit] -= delta * a;
                        for (int feature = 0; feature < dimensions; feature++)
                            hidden[unit][feature] -= gradient * features[feature];
                    }
                }
            }
        }
        return new TurnValueModel(hidden, output, bias);
    }

    private static double Activation(double[] weights, double[] features)
    {
        double sum = 0;
        for (int i = 0; i < weights.Length; i++) sum += weights[i] * features[i];
        return Math.Tanh(sum);
    }

    private static double Sigmoid(double value) => 1 / (1 + Math.Exp(-Math.Clamp(value, -40, 40)));
}
