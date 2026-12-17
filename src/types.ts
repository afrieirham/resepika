export type MealCategoryId =
  "breakfast" | "main" | "side" | "snack" | "dessert" | "drink";

export type Resepi = {
  id: string;
  title: string;
  postUrl: string;
  thumbnailUrl: string;
  caption: string;
  createdAt: string | null;
  categories: MealCategoryId[];
  ingredients: string[];
};

export type Recipe = Resepi;
