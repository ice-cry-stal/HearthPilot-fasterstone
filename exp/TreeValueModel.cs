internal sealed record TreeNode(int Feature, double Threshold, int Left, int Right, double Value);

internal sealed record TreeValueModel(double Initial, double LearningRate, TreeNode[][] Trees,
    bool DoubleInput = false, bool SigmoidOutput = false) : ITurnValueModel
{
    public double Predict(double[] features)
    {
        double score = Initial;
        foreach (var tree in Trees)
        {
            int index = 0;
            while (tree[index].Left >= 0)
            {
                var split = tree[index];
                double value = DoubleInput ? features[split.Feature] : (float)features[split.Feature];
                index = value <= split.Threshold ? split.Left : split.Right;
            }
            score += LearningRate * tree[index].Value;
        }
        return SigmoidOutput ? 1 / (1 + Math.Exp(-score)) : Math.Clamp(score, 0, 1);
    }
}
